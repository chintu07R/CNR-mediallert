const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
let scanEntries = [];
let medicines = [];
let reminders = [];
let scheduleTimes = [];
let medicineTimes = [];
let scheduleDoseDetails = {};
let medicineDoseDetails = {};
let cameraStream = null;
let prescriptionId = null;
let authUser = null;
let registrationMode = false;
let refreshTimer = null;
let dashboardRefreshTimer = null;
let isOfflineMode = false;
let activePhoneMedicine = null;
let phoneReminderTimes = [];

const OFFLINE_DB_NAME = "cnr-medi-allert-offline";
const OFFLINE_STORE_NAME = "dashboard";
const OFFLINE_LS_KEY = "cnr-medi-allert-offline-cache";
const ICS_WEEKDAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"];

const TIME_OF_DAY_LABELS = {
  morning: "Morning",
  afternoon: "Afternoon",
  night: "Night",
};
const MEAL_RELATION_LABELS = {
  before_food: "Before food",
  after_food: "After food",
  with_food: "With food",
  not_specified: "Food instruction not specified",
};
const doseGuidanceText = (item, includeDosage = true) => [
  includeDosage ? item.dosage || "" : "",
  TIME_OF_DAY_LABELS[item.time_of_day] || "",
  MEAL_RELATION_LABELS[item.meal_relation] || "",
].filter(Boolean).join(" · ");

const escapeHtml = (value = "") => String(value).replace(/[&<>"']/g, (char) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[char]));
const todayISO = () => {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Kolkata", year: "numeric", month: "2-digit", day: "2-digit",
  }).formatToParts(new Date());
  const values = Object.fromEntries(parts.map(({ type, value }) => [type, value]));
  return `${values.year}-${values.month}-${values.day}`;
};
const formatTime = (time) => {
  const [hour, minute] = time.split(":").map(Number);
  return new Intl.DateTimeFormat([], {
    timeZone: "UTC", hour: "numeric", minute: "2-digit",
  }).format(new Date(Date.UTC(2000, 0, 1, hour, minute)));
};
const currentTimeIST = () => {
  const parts = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  }).formatToParts(new Date());
  const values = Object.fromEntries(parts.map(({ type, value }) => [type, value]));
  return `${values.hour}:${values.minute}`;
};

async function api(url, options = {}) {
  let response;
  try {
    response = await fetch(url, {
      ...options,
      headers: {
        ...(options.body instanceof FormData ? {} : { "Content-Type": "application/json" }),
        ...options.headers,
      },
    });
  } catch (networkError) {
    const wrapped = new Error("You appear to be offline.");
    wrapped.isNetworkError = true;
    wrapped.cause = networkError;
    throw wrapped;
  }
  let data;
  try {
    data = await response.json();
  } catch {
    throw new Error(
      `The server returned an unexpected response (HTTP ${response.status}). Please retry; if scanning, try a smaller image.`,
    );
  }
  if (!response.ok) {
    if (response.status === 401 && !url.startsWith("/api/auth/")) {
      await updateAuthState("Your session expired. Sign in again.");
    }
    throw new Error(data.error || "The request could not be completed.");
  }
  return data;
}

function isOfflineError(error) {
  return Boolean(error?.isNetworkError || !navigator.onLine);
}

/* ---------------- Offline cache (IndexedDB + localStorage fallback) ---------------- */

function openOfflineDb() {
  return new Promise((resolve, reject) => {
    if (!("indexedDB" in window)) {
      reject(new Error("IndexedDB unavailable"));
      return;
    }
    const request = indexedDB.open(OFFLINE_DB_NAME, 1);
    request.onupgradeneeded = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains(OFFLINE_STORE_NAME)) {
        db.createObjectStore(OFFLINE_STORE_NAME);
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error || new Error("IndexedDB open failed"));
  });
}

function readLocalFallback() {
  try {
    const raw = localStorage.getItem(OFFLINE_LS_KEY);
    return raw ? JSON.parse(raw) : {};
  } catch {
    return {};
  }
}

function writeLocalFallback(data) {
  try {
    localStorage.setItem(OFFLINE_LS_KEY, JSON.stringify(data));
  } catch {
    // Ignore storage quota errors
  }
}

async function offlineCacheSet(key, value) {
  const existing = readLocalFallback();
  existing[key] = value;
  writeLocalFallback(existing);
  try {
    const db = await openOfflineDb();
    await new Promise((resolve, reject) => {
      const tx = db.transaction(OFFLINE_STORE_NAME, "readwrite");
      tx.objectStore(OFFLINE_STORE_NAME).put(value, key);
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
    db.close();
  } catch {
    // Already persisted to localStorage fallback
  }
}

async function offlineCacheGet(key) {
  try {
    const db = await openOfflineDb();
    const value = await new Promise((resolve, reject) => {
      const tx = db.transaction(OFFLINE_STORE_NAME, "readonly");
      const req = tx.objectStore(OFFLINE_STORE_NAME).get(key);
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
    db.close();
    if (value !== undefined) return value;
  } catch {
    // Fall back to localStorage below
  }
  const fallback = readLocalFallback();
  return fallback[key];
}

async function offlineCacheClear() {
  try {
    localStorage.removeItem(OFFLINE_LS_KEY);
  } catch {
    // Ignore
  }
  try {
    const db = await openOfflineDb();
    await new Promise((resolve, reject) => {
      const tx = db.transaction(OFFLINE_STORE_NAME, "readwrite");
      tx.objectStore(OFFLINE_STORE_NAME).clear();
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
    db.close();
  } catch {
    // Ignore
  }
}

async function setOfflineState(offline, savedAt = null) {
  isOfflineMode = offline;
  const banner = $("#offlineBanner");
  if (banner) banner.hidden = !offline;
  const savedLabel = $("#offlineSavedAt");
  if (savedLabel) {
    if (offline) {
      const ts = savedAt || await offlineCacheGet("savedAt");
      savedLabel.textContent = ts
        ? `(Last saved ${new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" }).format(new Date(ts))})`
        : "";
    } else {
      savedLabel.textContent = "";
    }
  }
  const scanBtn = $("#scanSubmitButton");
  const cameraBtn = $("#cameraButton");
  const offlineScanNote = $("#offlineScanNote");
  if (scanBtn) scanBtn.disabled = offline;
  if (cameraBtn) cameraBtn.disabled = offline;
  if (offlineScanNote) offlineScanNote.hidden = !offline;
  if (activePhoneMedicine) updatePhoneReminderLinks();
}

function renderDashboardHistoryTable(historyData) {
  const entries = Array.isArray(historyData?.entries) ? historyData.entries : [];
  $("#dashboardHistory").innerHTML = entries.length
    ? `<div class="table-wrap"><table><thead><tr><th>Date</th><th>Medicine</th><th>Confirmed schedule</th><th>Status</th></tr></thead><tbody>${entries.slice(0, 5).map((entry) => `<tr><td>${escapeHtml(entry.dose_date)} ${escapeHtml(entry.dose_time)}</td><td>${escapeHtml(entry.name)}</td><td>${escapeHtml(doseGuidanceText(entry))}</td><td>${escapeHtml(entry.status)}</td></tr>`).join("")}</tbody></table></div>`
    : `<div class="empty-state">No dose history yet.</div>`;
}

function renderDashboardPrescriptionsList(prescriptionData) {
  const list = Array.isArray(prescriptionData) ? prescriptionData : [];
  $("#dashboardPrescriptions").innerHTML = list.length
    ? list.slice(0, 5).map((item) => `<p class="prescription-history-item">Scan ${item.id} · ${escapeHtml(item.created_at)} · ${item.medicine_count} saved medicine(s)</p>`).join("")
    : `<div class="empty-state">No prescription scans yet.</div>`;
}

function renderHistoryTables(historyData, prescriptionData) {
  const entries = Array.isArray(historyData?.entries) ? historyData.entries : [];
  const prescriptions = Array.isArray(prescriptionData) ? prescriptionData : [];
  $("#prescriptionHistory").innerHTML = prescriptions.length
    ? `<div class="table-wrap"><table><thead><tr><th>Scan ID</th><th>Scanned at</th><th>Verified at</th><th>Saved entries</th></tr></thead><tbody>${prescriptions.map((item) => `<tr><td>${item.id}</td><td>${escapeHtml(item.created_at)}</td><td>${escapeHtml(item.verified_at || "Not verified")}</td><td>${item.medicine_count}</td></tr>`).join("")}</tbody></table></div>`
    : `<div class="empty-state">No prescription history.</div>`;
  $("#doseHistory").innerHTML = entries.length
    ? `<div class="table-wrap"><table><thead><tr><th>Date</th><th>Medicine</th><th>Confirmed schedule</th><th>Status</th></tr></thead><tbody>${entries.map((entry) => `<tr><td>${escapeHtml(entry.dose_date)} ${escapeHtml(entry.dose_time)}</td><td>${escapeHtml(entry.name)}</td><td>${escapeHtml(doseGuidanceText(entry))}</td><td>${escapeHtml(entry.status)}</td></tr>`).join("")}</tbody></table></div>`
    : `<div class="empty-state">No dose history.</div>`;
}

async function restoreOfflineDashboard() {
  const [cachedMeds, cachedReminders, cachedHistory, cachedPrescriptions, savedAt] = await Promise.all([
    offlineCacheGet("medicines"),
    offlineCacheGet("reminders"),
    offlineCacheGet("history"),
    offlineCacheGet("prescriptions"),
    offlineCacheGet("savedAt"),
  ]);
  medicines = Array.isArray(cachedMeds) ? cachedMeds : [];
  reminders = Array.isArray(cachedReminders?.items) ? cachedReminders.items : [];
  $("#statMedicines").textContent = medicines.length;
  renderMedicines();
  renderReminders();
  renderDashboardHistoryTable(cachedHistory);
  renderDashboardPrescriptionsList(cachedPrescriptions);
  renderHistoryTables(cachedHistory, cachedPrescriptions);
  await setOfflineState(true, savedAt);
}

/* ---------------- Phone reminder (.ics) & Google Calendar ---------------- */

const localDateTodayISO = () => {
  const now = new Date();
  const y = now.getFullYear();
  const m = String(now.getMonth() + 1).padStart(2, "0");
  const d = String(now.getDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
};

const pad2 = (n) => String(n).padStart(2, "0");

function getUserTimeZone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch {
    return "";
  }
}

function escapeIcsText(value = "") {
  return String(value)
    .replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/g, "")
    .replace(/\\/g, "\\\\")
    .replace(/;/g, "\\;")
    .replace(/,/g, "\\,")
    .replace(/\r\n|\r|\n/g, "\\n");
}

function foldIcsLine(line) {
  const encoder = new TextEncoder();
  if (encoder.encode(line).length <= 75) return line;
  const parts = [];
  let current = "";
  let currentBytes = 0;
  for (const ch of line) {
    const chBytes = encoder.encode(ch).length;
    const limit = parts.length === 0 ? 75 : 74;
    if (currentBytes + chBytes > limit) {
      parts.push(current);
      current = ch;
      currentBytes = chBytes;
    } else {
      current += ch;
      currentBytes += chBytes;
    }
  }
  if (current) parts.push(current);
  return parts.join("\r\n ");
}

function formatIcsOffset(offsetMinutesWest) {
  const totalMinutes = -offsetMinutesWest;
  const sign = totalMinutes >= 0 ? "+" : "-";
  const abs = Math.abs(totalMinutes);
  return `${sign}${pad2(Math.floor(abs / 60))}${pad2(abs % 60)}`;
}

function formatLocalDateTimeCompact(dateObj) {
  return `${dateObj.getFullYear()}${pad2(dateObj.getMonth() + 1)}${pad2(dateObj.getDate())}T${pad2(dateObj.getHours())}${pad2(dateObj.getMinutes())}${pad2(dateObj.getSeconds())}`;
}

function formatUtcDateTimeCompact(dateObj) {
  return `${dateObj.getUTCFullYear()}${pad2(dateObj.getUTCMonth() + 1)}${pad2(dateObj.getUTCDate())}T${pad2(dateObj.getUTCHours())}${pad2(dateObj.getUTCMinutes())}${pad2(dateObj.getUTCSeconds())}Z`;
}

function buildVTimezoneLines(tzId, year) {
  if (!tzId) return [];
  const jan = new Date(year, 0, 1, 12, 0, 0);
  const jul = new Date(year, 6, 1, 12, 0, 0);
  const janOff = jan.getTimezoneOffset();
  const julOff = jul.getTimezoneOffset();
  const lines = [
    "BEGIN:VTIMEZONE",
    `TZID:${tzId}`,
  ];
  if (janOff === julOff) {
    const offsetStr = formatIcsOffset(janOff);
    lines.push(
      "BEGIN:STANDARD",
      `TZOFFSETFROM:${offsetStr}`,
      `TZOFFSETTO:${offsetStr}`,
      "DTSTART:19700101T000000",
      "END:STANDARD",
    );
  } else {
    // Detect DST transitions in the given year
    const standardOffset = Math.max(janOff, julOff);
    const transitions = [];
    let prevOffset = new Date(year, 0, 1, 0, 0, 0).getTimezoneOffset();
    for (let day = 1; day <= 366; day += 1) {
      const probe = new Date(year, 0, day, 0, 0, 0);
      if (probe.getFullYear() !== year) break;
      const offset = probe.getTimezoneOffset();
      if (offset !== prevOffset) {
        // Refine transition to the exact minute-ish hour
        let exact = new Date(year, 0, day - 1, 0, 0, 0);
        for (let h = 0; h < 24; h += 1) {
          const check = new Date(year, 0, day - 1, h, 0, 0);
          if (check.getTimezoneOffset() === offset) {
            exact = check;
            break;
          }
        }
        transitions.push({
          type: offset === standardOffset ? "STANDARD" : "DAYLIGHT",
          from: formatIcsOffset(prevOffset),
          to: formatIcsOffset(offset),
          dtstart: formatLocalDateTimeCompact(exact),
        });
        prevOffset = offset;
      }
    }
    if (transitions.length) {
      for (const tr of transitions) {
        lines.push(
          `BEGIN:${tr.type}`,
          `TZOFFSETFROM:${tr.from}`,
          `TZOFFSETTO:${tr.to}`,
          `DTSTART:${tr.dtstart}`,
          `END:${tr.type}`,
        );
      }
    } else {
      const offsetStr = formatIcsOffset(new Date().getTimezoneOffset());
      lines.push(
        "BEGIN:STANDARD",
        `TZOFFSETFROM:${offsetStr}`,
        `TZOFFSETTO:${offsetStr}`,
        "DTSTART:19700101T000000",
        "END:STANDARD",
      );
    }
  }
  lines.push("END:VTIMEZONE");
  return lines;
}

function buildRRule(repeat, weekdays, endDate, useUtcUntil = true) {
  let rule = "";
  if (repeat === "weekly") {
    const validDays = [...new Set(weekdays)]
      .filter((day) => Number.isInteger(day) && day >= 0 && day <= 6)
      .sort((a, b) => a - b);
    const byDay = (validDays.length ? validDays : [0]).map((day) => ICS_WEEKDAYS[day]).join(",");
    rule = `FREQ=WEEKLY;BYDAY=${byDay}`;
  } else {
    rule = "FREQ=DAILY";
  }
  if (endDate) {
    const [ey, em, ed] = endDate.split("-").map(Number);
    if (ey && em && ed) {
      const endLocal = new Date(ey, em - 1, ed, 23, 59, 59);
      rule += useUtcUntil
        ? `;UNTIL=${formatUtcDateTimeCompact(endLocal)}`
        : `;UNTIL=${ey}${pad2(em)}${pad2(ed)}T235959`;
    }
  }
  return rule;
}

function medicineReminderDescription(medicine, timeStr = "") {
  const parts = [];
  if (medicine.dosage) parts.push(`Dosage: ${medicine.dosage}`);
  if (medicine.frequency) parts.push(`Frequency: ${medicine.frequency}`);
  if (medicine.duration) parts.push(`Duration: ${medicine.duration}`);
  const detail = (medicine.dose_details || []).find((item) => item.time === timeStr);
  if (detail) {
    const tod = TIME_OF_DAY_LABELS[detail.time_of_day];
    const meal = MEAL_RELATION_LABELS[detail.meal_relation];
    if (tod) parts.push(`Time of day: ${tod}`);
    if (meal) parts.push(`Food: ${meal}`);
  }
  parts.push("Added from CNR Medi Allert.");
  return parts.join("\n");
}

function generateMedicineIcs({ medicine, times, repeat, weekdays, startDate, endDate }) {
  const tzId = getUserTimeZone();
  const [sy, sm, sd] = startDate.split("-").map(Number);
  const dtStamp = formatUtcDateTimeCompact(new Date());
  const rrule = buildRRule(repeat, weekdays, endDate, Boolean(tzId));
  const lines = [
    "BEGIN:VCALENDAR",
    "VERSION:2.0",
    "PRODID:-//CNR Medi Allert//Medicine Reminder//EN",
    "CALSCALE:GREGORIAN",
    "METHOD:PUBLISH",
  ];
  if (tzId) {
    lines.push(`X-WR-TIMEZONE:${tzId}`);
    lines.push(...buildVTimezoneLines(tzId, sy));
  }
  const safeName = medicine.name || "Medicine";
  times.forEach((timeStr, idx) => {
    const [hour, minute] = timeStr.split(":").map(Number);
    const startLocal = new Date(sy, sm - 1, sd, hour, minute, 0);
    const endLocal = new Date(startLocal.getTime() + 15 * 60 * 1000);
    const uidPart = `${medicine.id || "med"}-${idx}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const description = medicineReminderDescription(medicine, timeStr);
    const dtStartProp = tzId
      ? `DTSTART;TZID=${tzId}:${formatLocalDateTimeCompact(startLocal)}`
      : `DTSTART:${formatLocalDateTimeCompact(startLocal)}`;
    const dtEndProp = tzId
      ? `DTEND;TZID=${tzId}:${formatLocalDateTimeCompact(endLocal)}`
      : `DTEND:${formatLocalDateTimeCompact(endLocal)}`;
    lines.push(
      "BEGIN:VEVENT",
      `UID:${uidPart}@cnr-medi-allert`,
      `DTSTAMP:${dtStamp}`,
      dtStartProp,
      dtEndProp,
      `SUMMARY:${escapeIcsText(safeName)}`,
      `DESCRIPTION:${escapeIcsText(description)}`,
      `RRULE:${rrule}`,
      "BEGIN:VALARM",
      "TRIGGER:PT0M",
      "ACTION:DISPLAY",
      `DESCRIPTION:${escapeIcsText(`Take ${safeName}`)}`,
      "END:VALARM",
      "END:VEVENT",
    );
  });
  lines.push("END:VCALENDAR");
  return `${lines.map(foldIcsLine).join("\r\n")}\r\n`;
}

function downloadIcsFile(content, medicineName) {
  const slug = String(medicineName || "medicine")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 50) || "medicine";
  const blob = new Blob([content], { type: "text/calendar;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `${slug}-reminder.ics`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function buildGoogleCalendarUrl({ medicine, times, repeat, weekdays, startDate, endDate }) {
  const timeStr = times[0] || "09:00";
  const [sy, sm, sd] = (startDate || localDateTodayISO()).split("-").map(Number);
  const [hour, minute] = timeStr.split(":").map(Number);
  const startLocal = new Date(sy, sm - 1, sd, hour, minute, 0);
  const endLocal = new Date(startLocal.getTime() + 15 * 60 * 1000);
  const tzId = getUserTimeZone();
  const params = new URLSearchParams({
    action: "TEMPLATE",
    text: medicine.name || "Medicine reminder",
    dates: `${formatLocalDateTimeCompact(startLocal)}/${formatLocalDateTimeCompact(endLocal)}`,
    details: medicineReminderDescription(medicine, timeStr),
    recur: `RRULE:${buildRRule(repeat, weekdays, endDate, true)}`,
  });
  if (tzId) params.set("ctz", tzId);
  return `https://calendar.google.com/calendar/render?${params.toString()}`;
}

function getSelectedPhoneWeekdays() {
  return $$('input[name="phoneReminderDay"]:checked').map((input) => Number(input.value));
}

function renderPhoneTimeChips() {
  addTimeChip("#phoneReminderTimeChips", phoneReminderTimes, (value) => {
    const idx = phoneReminderTimes.indexOf(value);
    if (idx >= 0) phoneReminderTimes.splice(idx, 1);
    renderPhoneTimeChips();
    updatePhoneReminderLinks();
  });
}

function updatePhoneReminderLinks() {
  const link = $("#googleCalendarLink");
  const note = $("#phoneReminderGcalNote");
  if (!activePhoneMedicine || !link) return;
  const repeat = $("#phoneReminderRepeat").value;
  const weekdays = getSelectedPhoneWeekdays();
  const startDate = $("#phoneReminderStartDate").value || localDateTodayISO();
  const endDate = $("#phoneReminderEndDate").value || "";
  const url = buildGoogleCalendarUrl({
    medicine: activePhoneMedicine,
    times: phoneReminderTimes.length ? phoneReminderTimes : ["09:00"],
    repeat,
    weekdays,
    startDate,
    endDate,
  });
  link.href = url;
  if (isOfflineMode || !navigator.onLine) {
    link.setAttribute("aria-disabled", "true");
    note.textContent = "Google Calendar needs internet. Use \"Download .ics file\" while offline.";
  } else {
    link.removeAttribute("aria-disabled");
    note.textContent = phoneReminderTimes.length > 1
      ? "The .ics file includes all selected reminder times. Google Calendar opens the first reminder time."
      : "Optional: Google Calendar opens in a new tab. The .ics file works offline on iPhone, Android, and desktop.";
  }
}

function showPhoneReminderError(message) {
  const el = $("#phoneReminderError");
  if (!message) {
    el.hidden = true;
    el.textContent = "";
    return;
  }
  el.textContent = message;
  el.hidden = false;
}

function openPhoneReminderDialog(medicineId, fallbackInfo = null) {
  const medicine = medicines.find((item) => item.id === medicineId) || fallbackInfo;
  if (!medicine) return;
  activePhoneMedicine = medicine;
  showPhoneReminderError("");
  $("#phoneReminderTitle").textContent = `Add reminder: ${medicine.name}`;
  $("#phoneReminderMedicineInfo").textContent = [
    medicine.dosage,
    medicine.frequency,
    medicine.duration,
  ].filter(Boolean).join(" · ") || "Choose reminder time(s) and repeat schedule to create an offline phone alarm.";

  phoneReminderTimes = Array.isArray(medicine.reminder_times) && medicine.reminder_times.length
    ? [...new Set(medicine.reminder_times)].sort()
    : [fallbackInfo?.dose_time || "09:00"];
  $("#phoneReminderTimeInput").value = "";
  renderPhoneTimeChips();

  const isWeekly = medicine.schedule_type === "weekly";
  $("#phoneReminderRepeat").value = isWeekly ? "weekly" : "daily";
  $("#phoneReminderDaysField").hidden = !isWeekly;
  const weekdaySet = new Set(Array.isArray(medicine.weekdays) ? medicine.weekdays : []);
  $$('input[name="phoneReminderDay"]').forEach((checkbox) => {
    checkbox.checked = weekdaySet.has(Number(checkbox.value));
  });

  $("#phoneReminderStartDate").value = medicine.start_date || localDateTodayISO();
  $("#phoneReminderEndDate").value = medicine.end_date || "";

  const tzId = getUserTimeZone();
  $("#phoneReminderTzNote").textContent = tzId
    ? `Uses your local timezone (${tzId}) with an alarm right at the scheduled time (TRIGGER:PT0M).`
    : "Uses your device's local time with an alarm right at the scheduled time (TRIGGER:PT0M).";

  updatePhoneReminderLinks();
  const dialog = $("#phoneReminderDialog");
  if (typeof dialog.showModal === "function") {
    dialog.showModal();
  } else {
    dialog.setAttribute("open", "");
  }
}

function closePhoneReminderDialog() {
  const dialog = $("#phoneReminderDialog");
  if (typeof dialog.close === "function" && dialog.open) {
    dialog.close();
  } else {
    dialog.removeAttribute("open");
  }
}

function addPhoneTimeFromInput() {
  const value = $("#phoneReminderTimeInput").value;
  if (!value) {
    showPhoneReminderError("Choose a reminder time first.");
    return;
  }
  showPhoneReminderError("");
  if (!phoneReminderTimes.includes(value)) {
    phoneReminderTimes.push(value);
    phoneReminderTimes.sort();
  }
  $("#phoneReminderTimeInput").value = "";
  renderPhoneTimeChips();
  updatePhoneReminderLinks();
}

function handlePhoneReminderSubmit(event) {
  event.preventDefault();
  if (!activePhoneMedicine) return;
  const pendingTime = $("#phoneReminderTimeInput").value;
  if (pendingTime && !phoneReminderTimes.includes(pendingTime)) {
    phoneReminderTimes.push(pendingTime);
    phoneReminderTimes.sort();
    $("#phoneReminderTimeInput").value = "";
    renderPhoneTimeChips();
  }
  if (!phoneReminderTimes.length) {
    showPhoneReminderError("Add at least one reminder time.");
    return;
  }
  const repeat = $("#phoneReminderRepeat").value;
  const weekdays = getSelectedPhoneWeekdays();
  if (repeat === "weekly" && !weekdays.length) {
    showPhoneReminderError("Select at least one day of the week.");
    return;
  }
  const startDate = $("#phoneReminderStartDate").value;
  const endDate = $("#phoneReminderEndDate").value;
  if (!startDate) {
    showPhoneReminderError("Choose a start date.");
    return;
  }
  if (endDate && endDate < startDate) {
    showPhoneReminderError("End date cannot be before start date.");
    return;
  }
  showPhoneReminderError("");
  const icsContent = generateMedicineIcs({
    medicine: activePhoneMedicine,
    times: phoneReminderTimes,
    repeat,
    weekdays,
    startDate,
    endDate,
  });
  downloadIcsFile(icsContent, activePhoneMedicine.name);
  closePhoneReminderDialog();
  showStatus(`Downloaded .ics reminder for ${activePhoneMedicine.name}. Open the file on your phone to add the alarm.`);
}

function showStatus(message, isError = false) {
  const status = $("#appStatus");
  status.textContent = message;
  status.classList.toggle("warning-text", isError);
}

function updateAuthMode(needsSetup = false) {
  const heading = registrationMode ? "Create your account" : "Sign in";
  $("#authHeading").textContent = needsSetup ? "Create your account" : heading;
  $("#authSubmit").textContent = needsSetup || registrationMode ? "Create account" : "Sign in";
  $("#authDescription").textContent = needsSetup
    ? "Create a name and a 4–8 digit PIN. Existing local medicine records will belong to this first account."
    : registrationMode
      ? "Create a separate account for your medicine records on this computer."
      : "Use your name and PIN to access your medicines and reminders.";
  $("#authModeToggle").textContent = registrationMode
    ? "Already have an account? Sign in"
    : "Create a new account";
  $("#authModeToggle").hidden = needsSetup;
  $("#authPin").autocomplete = registrationMode || needsSetup ? "new-password" : "current-password";
}

function startAuthenticatedPolling() {
  if (refreshTimer) return;
  loadDashboard();
  loadMedicines();
  refreshTimer = setInterval(loadReminders, 30000);
  dashboardRefreshTimer = setInterval(loadDashboard, 60000);
}

async function updateAuthState(message = "") {
  try {
    const state = await api("/api/auth/status");
    authUser = state.authenticated ? state.user : null;
    $("#authScreen").hidden = Boolean(authUser);
    $("#appShell").hidden = !authUser;
    if (authUser) {
      $("#currentUserName").textContent = authUser.name;
      await offlineCacheSet("authUser", authUser);
      await setOfflineState(!navigator.onLine);
      startAuthenticatedPolling();
    } else {
      if (refreshTimer) {
        clearInterval(refreshTimer);
        refreshTimer = null;
      }
      if (dashboardRefreshTimer) {
        clearInterval(dashboardRefreshTimer);
        dashboardRefreshTimer = null;
      }
      registrationMode = Boolean(state.needs_setup);
      updateAuthMode(Boolean(state.needs_setup));
      $("#authStatus").textContent = message;
    }
  } catch (error) {
    if (isOfflineError(error)) {
      const cachedUser = await offlineCacheGet("authUser");
      if (cachedUser) {
        authUser = cachedUser;
        $("#authScreen").hidden = true;
        $("#appShell").hidden = false;
        $("#currentUserName").textContent = authUser.name;
        await restoreOfflineDashboard();
        return;
      }
      await setOfflineState(true);
    }
    $("#authScreen").hidden = false;
    $("#appShell").hidden = true;
    $("#authStatus").textContent = message || (isOfflineError(error)
      ? "You are offline. Connect to the internet to sign in for the first time."
      : error.message);
  }
}

async function submitAuth(event) {
  event.preventDefault();
  const endpoint = registrationMode ? "/api/auth/register" : "/api/auth/login";
  try {
    await api(endpoint, {
      method: "POST",
      body: JSON.stringify({
        name: $("#authName").value.trim(),
        pin: $("#authPin").value,
      }),
    });
    $("#authPin").value = "";
    $("#authStatus").textContent = "";
    await updateAuthState();
  } catch (error) {
    $("#authStatus").textContent = error.message;
  }
}

async function signOut() {
  let endpoint = "";
  let cleanupWarning = "";
  if ("serviceWorker" in navigator) {
    try {
      const registration = await navigator.serviceWorker.getRegistration();
      const subscription = await registration?.pushManager?.getSubscription();
      endpoint = subscription?.endpoint || "";
    } catch (error) {
      cleanupWarning = `Could not check this browser's notification subscription: ${error.message}`;
    }
  }
  try {
    await api("/api/auth/logout", {
      method: "POST",
      body: JSON.stringify({ endpoint }),
    });
    scanEntries = [];
    medicines = [];
    reminders = [];
    prescriptionId = null;
    await offlineCacheClear();
    await updateAuthState(cleanupWarning);
  } catch (error) {
    showStatus(error.message, true);
  }
}

function navigate(page) {
  const section = $(`#page-${page}`);
  if (!section) return;
  $$(".page").forEach((item) => item.classList.toggle("active", item === section));
  $$(".nav-link").forEach((button) => button.classList.toggle("active", button.dataset.page === page));
  $("#pageCrumb").textContent = $(".nav-link.active")?.textContent.trim() || "Dashboard";
  $("#sidebar").classList.remove("open");
  if (page !== "scanner" && cameraStream) stopCamera();
  section.scrollIntoView({ behavior: "smooth", block: "start" });
  if (page === "dashboard") loadDashboard();
  if (page === "reminders") loadReminders();
  if (page === "medicines") loadMedicines();
  if (page === "history") loadHistory();
}

function renderCandidateRows() {
  $("#scannedMedicineRows").innerHTML = scanEntries.map((entry, index) => {
    const editable = entry.editing ? "" : "readonly";
    const catalog = [
      entry.exactMatches.length
        ? `<small><b>Exact catalogue match:</b> ${entry.exactMatches.map(escapeHtml).join(", ")}</small>`
        : "",
      entry.possibleMatches.length
        ? `<small><b>Possible matches (not substitutions):</b> ${entry.possibleMatches.map(escapeHtml).join(", ")}</small>`
        : "",
    ].join("");
    const confidence = Number.isFinite(entry.confidence)
      ? `<small>OCR confidence: ${Math.round(entry.confidence * 100)}%</small>`
      : "";
    return `<tr>
      <td>${index + 1}</td>
      <td>
        <input data-scan-index="${index}" data-field="name" aria-label="Medicine name ${index + 1}" value="${escapeHtml(entry.name)}" placeholder="Unclear — enter only if you can read it" ${editable}>
        <span class="status-pill ${entry.verified ? "verified" : "warning"}">${entry.verified ? "Verified by user" : "Needs verification"}</span>
        ${confidence}${catalog}
        <div class="scan-row-actions">
          <button class="text-button" type="button" data-edit="${index}">${entry.editing ? "Save edit" : "Edit"}</button>
          <button class="text-button" type="button" data-verify="${index}" ${entry.name.trim() ? "" : "disabled"}>Verify</button>
          <button class="text-button danger-text" type="button" data-remove="${index}">Remove</button>
        </div>
      </td>
      ${["dosage", "frequency", "duration"].map((field) => `
        <td><input data-scan-index="${index}" data-field="${field}" aria-label="${field} ${index + 1}" value="${escapeHtml(entry[field])}" ${editable}></td>
      `).join("")}
    </tr>`;
  }).join("");
  $("#extractedPanel").hidden = false;
  $("#scanEmptyState").hidden = scanEntries.length > 0;
  populateScheduleMedicines();
}

function invalidateCandidate(entry) {
  entry.verified = false;
  entry.exactMatches = [];
  entry.possibleMatches = [];
}

async function scanPrescription(event) {
  event.preventDefault();
  if (!navigator.onLine) {
    const msg = "Scanning needs internet. You are currently offline — saved medicines and .ics phone reminders still work.";
    $("#scanStatus").textContent = msg;
    showStatus(msg, true);
    return;
  }
  const file = $("#prescriptionFile").files[0];
  if (!file) {
    $("#scanStatus").textContent = "Choose or capture a prescription image first.";
    return;
  }
  $("#scanStatus").textContent = "Enhancing and scanning prescription…";
  $("#extractedPanel").hidden = true;
  const form = new FormData();
  form.append("image", file);
  try {
    const result = await api("/api/scan", { method: "POST", body: form });
    if (!Array.isArray(result.medicine_candidates) || !Number.isInteger(result.prescription_id)) {
      throw new Error("The scan response did not contain the expected prescription results.");
    }
    prescriptionId = result.prescription_id;
    scanEntries = result.medicine_candidates.map((candidate) => ({
      name: String(candidate.name || ""),
      dosage: String(candidate.dosage || ""),
      frequency: String(candidate.frequency || ""),
      duration: String(candidate.duration || ""),
      confidence: candidate.confidence == null ? null : Number(candidate.confidence),
      verified: false,
      editing: false,
      saved: false,
      exactMatches: [],
      possibleMatches: [],
    }));
    scheduleTimes = [];
    scheduleDoseDetails = {};
    $("#scheduleTime").value = "";
    $("#scheduleTimeOfDay").value = "";
    $("#scheduleMealRelation").value = "not_specified";
    $("#confirmSchedule").checked = false;
    renderCandidateRows();
    $("#scheduleStartDate").value = todayISO();
    $("#scheduleEditor").hidden = scanEntries.length === 0;
    $("#scanStatus").textContent = scanEntries.length
      ? "No OCR result is approved automatically. Check every field against the image; unclear names remain unverified."
      : "No likely medicine name was recognized. No medicine name was guessed.";
  } catch (error) {
    $("#scanStatus").textContent = error.message;
  }
}

async function verifyCandidate(index) {
  const entry = scanEntries[index];
  if (!entry || !entry.name.trim() || entry.editing) return;
  try {
    const catalog = await api(`/api/medicine-catalog?name=${encodeURIComponent(entry.name.trim())}`);
    entry.exactMatches = catalog.exact_matches || [];
    entry.possibleMatches = catalog.possible_matches || [];
  } catch (error) {
    showStatus(`Catalogue unavailable: ${error.message}. You can still verify the prescription image manually.`, true);
  }
  entry.verified = window.confirm(
    `Compare the name, dosage, frequency, and duration with the original prescription. Are these values exactly as written? Catalogue matches do not verify handwriting.`,
  );
  renderCandidateRows();
}

function addTimeChip(targetId, times, removeFunction, labels = {}) {
  $(targetId).innerHTML = times.map((time) => `
    <span class="time-chip">${escapeHtml(labels[time] || formatTime(time))}
      <button type="button" data-remove-time="${escapeHtml(time)}" aria-label="Remove ${escapeHtml(time)}">×</button>
    </span>`).join("");
  $$("[data-remove-time]", $(targetId)).forEach((button) => {
    button.addEventListener("click", () => removeFunction(button.dataset.removeTime));
  });
}

function populateScheduleMedicines() {
  const select = $("#scheduleMedicine");
  const selected = select.value;
  const available = scanEntries
    .map((entry, index) => ({ entry, index }))
    .filter(({ entry }) => entry.verified && !entry.saved);
  select.innerHTML = available.map(({ entry, index }) =>
    `<option value="${index}">${escapeHtml(entry.name)}</option>`
  ).join("");
  if (available.some(({ index }) => String(index) === selected)) select.value = selected;
  if (selected !== select.value) {
    scheduleTimes = [];
    scheduleDoseDetails = {};
    $("#confirmSchedule").checked = false;
    $("#scheduleTime").value = "";
    $("#scheduleTimeOfDay").value = "";
    $("#scheduleMealRelation").value = "not_specified";
    renderDoseTimeChips("#scheduleTimeChips", scheduleTimes, scheduleDoseDetails);
  }
  $("#scheduleEditor").hidden = available.length === 0;
}

async function saveScannedMedicine(withSchedule) {
  const index = Number($("#scheduleMedicine").value);
  const entry = scanEntries[index];
  if (!entry || !entry.verified) {
    showStatus("Verify this medicine against the original before saving.", true);
    return;
  }
  if (withSchedule && !$("#confirmSchedule").checked) {
    showStatus("Confirm the exact schedule after checking the prescription.", true);
    return;
  }
  if (withSchedule && $("#scheduleTime").value && !addDoseTime(
    "#scheduleTime",
    "#scheduleTimeOfDay",
    "#scheduleMealRelation",
    scheduleTimes,
    scheduleDoseDetails,
    "#scheduleTimeChips",
  )) return;
  if (withSchedule && !scheduleTimes.length) {
    showStatus("Enter an exact reminder time. Frequency alone cannot set clock times.", true);
    return;
  }
  if (withSchedule && scheduleTimes.some((time) =>
    !scheduleDoseDetails[time]?.time_of_day || !scheduleDoseDetails[time]?.meal_relation
  )) {
    showStatus("Choose a time-of-day and food instruction for every reminder time.", true);
    return;
  }
  const scheduleType = withSchedule ? $("#scheduleType").value : "daily";
  const payload = {
    name: entry.name.trim(),
    dosage: entry.dosage.trim(),
    frequency: entry.frequency.trim(),
    duration: entry.duration.trim(),
    start_date: withSchedule ? $("#scheduleStartDate").value : todayISO(),
    end_date: withSchedule ? $("#scheduleEndDate").value : "",
    schedule_type: scheduleType,
    reminder_times: withSchedule ? scheduleTimes : [],
    dose_details: withSchedule
      ? scheduleTimes.map((time) => scheduleDoseDetails[time])
      : [],
    weekdays: withSchedule ? [...$("#scheduleWeekdays").selectedOptions].map((option) => Number(option.value)) : [],
    custom_dates: withSchedule ? $("#scheduleCustomDates").value.split(",").map((value) => value.trim()).filter(Boolean) : [],
    prescription_id: prescriptionId,
    confirmed: true,
    verified: true,
  };
  try {
    await api("/api/medicines", { method: "POST", body: JSON.stringify(payload) });
    entry.saved = true;
    scheduleTimes = [];
    scheduleDoseDetails = {};
    $("#confirmSchedule").checked = false;
    renderDoseTimeChips("#scheduleTimeChips", scheduleTimes, scheduleDoseDetails);
    renderCandidateRows();
    await Promise.all([loadMedicines(), loadDashboard(), loadReminders()]);
    showStatus(withSchedule
      ? "Verified medicine and reminder schedule saved. No dose was marked as taken."
      : "Verified medicine saved without reminders. No dose was marked as taken.");
  } catch (error) {
    showStatus(error.message, true);
  }
}

function renderMedicines() {
  const target = $("#medicineList");
  target.innerHTML = medicines.length ? medicines.map((medicine) => {
    const details = Object.fromEntries(
      (medicine.dose_details || []).map((detail) => [detail.time, detail]),
    );
    const scheduleText = (medicine.reminder_times || []).map((time) => {
      const detail = details[time] || {};
      return [
        formatTime(time),
        TIME_OF_DAY_LABELS[detail.time_of_day] || "",
        MEAL_RELATION_LABELS[detail.meal_relation] || "",
      ].filter(Boolean).join(" · ");
    }).join(", ");
    const gcalUrl = buildGoogleCalendarUrl({
      medicine,
      times: medicine.reminder_times?.length ? medicine.reminder_times : ["09:00"],
      repeat: medicine.schedule_type === "weekly" ? "weekly" : "daily",
      weekdays: medicine.weekdays || [],
      startDate: medicine.start_date || localDateTodayISO(),
      endDate: medicine.end_date || "",
    });
    return `<article class="medicine-card">
      <div class="medicine-card-top"><span class="medicine-avatar">${escapeHtml(medicine.name.slice(0, 1).toUpperCase())}</span><span class="status-pill verified">${escapeHtml(medicine.verification_status || "Verified")}</span></div>
      <h3>${escapeHtml(medicine.name)}</h3>
      <p class="medicine-dose">${escapeHtml([medicine.dosage, medicine.frequency, medicine.duration].filter(Boolean).join(" · ") || "No dosage details entered")}</p>
      <div class="medicine-meta">${escapeHtml(scheduleText || "No reminders")}</div>
      <div class="medicine-card-actions">
        <div class="medicine-reminder-actions">
          <button class="button button-small button-outline" data-add-phone-reminder="${medicine.id}" type="button">Add reminder to phone</button>
          <a class="button button-small button-outline button-link-subtle" href="${escapeHtml(gcalUrl)}" target="_blank" rel="noopener noreferrer">Add to Google Calendar</a>
        </div>
        <div class="medicine-edit-actions">
          <button class="text-button" data-edit-medicine="${medicine.id}" type="button">Edit</button>
          <button class="text-button danger-text" data-delete-medicine="${medicine.id}" type="button">Delete</button>
        </div>
      </div>
    </article>`;
  }).join("") : `<div class="empty-state full-width">No verified medicines saved.</div>`;
  $$("[data-add-phone-reminder]").forEach((button) => button.addEventListener("click", () => openPhoneReminderDialog(Number(button.dataset.addPhoneReminder))));
  $$("[data-edit-medicine]").forEach((button) => button.addEventListener("click", () => openMedicineForm(Number(button.dataset.editMedicine))));
  $$("[data-delete-medicine]").forEach((button) => button.addEventListener("click", () => deleteMedicine(Number(button.dataset.deleteMedicine))));
}

async function loadMedicines() {
  try {
    medicines = await api("/api/medicines");
    await Promise.all([
      offlineCacheSet("medicines", medicines),
      offlineCacheSet("savedAt", new Date().toISOString()),
    ]);
    await setOfflineState(!navigator.onLine);
    renderMedicines();
  } catch (error) {
    if (isOfflineError(error)) {
      const cached = await offlineCacheGet("medicines");
      medicines = Array.isArray(cached) ? cached : [];
      renderMedicines();
      await setOfflineState(true);
      return;
    }
    showStatus(error.message, true);
  }
}

function renderReminders() {
  const container = $("#reminderList");
  container.innerHTML = reminders.length ? reminders.map((reminder) => {
    const time = reminder.snoozed_until ? reminder.snoozed_until.slice(11, 16) : reminder.dose_time;
    const guidance = doseGuidanceText(reminder);
    return `<div class="schedule-item">
      <div class="schedule-time">${escapeHtml(formatTime(time))}</div>
      <div class="schedule-details"><b>${escapeHtml(reminder.name)}</b><span>${escapeHtml(guidance)}</span></div>
      <span class="status-pill ${escapeHtml(reminder.status)}">${escapeHtml(reminder.status)}</span>
      <div class="schedule-actions">
        ${reminder.status !== "taken" ? `<button class="button button-small button-success" data-dose-action="taken" data-dose-id="${reminder.id}">Taken</button>` : ""}
        ${reminder.status === "pending" ? `<button class="button button-small button-outline" data-dose-action="snooze" data-dose-id="${reminder.id}">Snooze 10 min</button>` : ""}
        ${reminder.status !== "skipped" ? `<button class="button button-small button-outline" data-dose-action="skipped" data-dose-id="${reminder.id}">Skip</button>` : ""}
        <button class="button button-small button-outline" type="button" data-reminder-phone="${reminder.medicine_id}" data-reminder-name="${escapeHtml(reminder.name)}" data-reminder-time="${escapeHtml(reminder.dose_time)}" data-reminder-dosage="${escapeHtml(reminder.dosage || "")}">Add reminder to phone</button>
      </div>
    </div>`;
  }).join("") : `<div class="empty-state">No medicines scheduled for today.</div>`;
  const upcoming = reminders.filter((item) => item.status === "pending").slice(0, 5);
  $("#dashboardUpcoming").innerHTML = upcoming.length
    ? upcoming.map((item) => {
      const displayTime = item.snoozed_until ? item.snoozed_until.slice(11, 16) : item.dose_time;
      return `<div class="schedule-item"><div class="schedule-time">${escapeHtml(formatTime(displayTime))}</div><div class="schedule-details"><b>${escapeHtml(item.name)}</b><span>${escapeHtml(doseGuidanceText(item))}</span><div class="schedule-item-extra"><button class="button button-small button-outline" type="button" data-reminder-phone="${item.medicine_id}" data-reminder-name="${escapeHtml(item.name)}" data-reminder-time="${escapeHtml(item.dose_time)}" data-reminder-dosage="${escapeHtml(item.dosage || "")}">Add reminder to phone</button></div></div><span class="status-pill pending">Pending</span></div>`;
    }).join("")
    : `<div class="empty-state">No upcoming reminders today.</div>`;
  $("#statActive").textContent = reminders.filter((item) => item.status === "pending").length;
  $("#statTaken").textContent = reminders.filter((item) => item.status === "taken").length;
  $("#statPending").textContent = reminders.filter((item) => item.status === "pending" || item.status === "missed").length;
}

async function loadReminders() {
  try {
    const dateKey = todayISO();
    reminders = await api(`/api/reminders?date=${dateKey}`);
    await offlineCacheSet("reminders", { date: dateKey, items: reminders });
    renderReminders();
    await checkForegroundNotifications();
  } catch (error) {
    if (isOfflineError(error)) {
      const cached = await offlineCacheGet("reminders");
      reminders = Array.isArray(cached?.items) ? cached.items : [];
      renderReminders();
      await setOfflineState(true);
      return;
    }
    showStatus(error.message, true);
  }
}

async function updateDose(id, action) {
  try {
    if (action === "snooze") {
      await api(`/api/doses/${id}/snooze`, { method: "POST", body: JSON.stringify({ minutes: 10 }) });
    } else {
      await api(`/api/doses/${id}`, { method: "PATCH", body: JSON.stringify({ status: action }) });
    }
    await Promise.all([loadReminders(), loadHistory()]);
  } catch (error) {
    showStatus(error.message, true);
  }
}

function showReminderFallback(item, targetTime) {
    $("#reminderAlertText").textContent =
      `Medicine reminder: ${item.name} · Scheduled for ${targetTime}`;
    $("#reminderAlert").hidden = false;
    if ("vibrate" in navigator) navigator.vibrate([180, 80, 180]);
}

async function checkForegroundNotifications() {
  const minute = currentTimeIST();
    for (const item of reminders.filter((reminder) => reminder.status === "pending")) {
    const targetTime = item.snoozed_until ? item.snoozed_until.slice(11, 16) : item.dose_time;
    const key = `medialert-dose-${item.id}-${item.dose_date}-${targetTime}`;
      if (targetTime !== minute || sessionStorage.getItem(key)) continue;
      sessionStorage.setItem(key, "sent");
      const title = `Medicine reminder: ${item.name}`;
      const body = [doseGuidanceText(item), `Scheduled for ${targetTime}`].filter(Boolean).join(" · ");
      let notified = false;
      if ("Notification" in window && Notification.permission === "granted") {
        if ("serviceWorker" in navigator) {
          try {
            const registration = await navigator.serviceWorker.getRegistration();
            if (registration) {
              await registration.showNotification(title, {
                body,
                tag: key,
              });
              notified = true;
            }
          } catch (error) {
            console.warn("Service worker notification failed; showing an in-app reminder.", error);
        }
      }
        if (!notified) {
          try {
            new Notification(title, { body, tag: key });
            notified = true;
          } catch (error) {
            console.warn("System notification failed; showing an in-app reminder.", error);
          }
      }
    }
      if (!notified) showReminderFallback(item, targetTime);
    }
}

function renderTimeChips(target, times, removeTime, doseDetails = {}) {
  const labels = Object.fromEntries(times.map((time) => {
    const detail = doseDetails[time] || {};
    return [time, [
      formatTime(time),
      TIME_OF_DAY_LABELS[detail.time_of_day] || "",
      MEAL_RELATION_LABELS[detail.meal_relation] || "",
    ].filter(Boolean).join(" · ")];
  }));
  addTimeChip(target, times, (value) => {
    removeTime(value);
    delete doseDetails[value];
    renderTimeChips(target, times, removeTime, doseDetails);
  }, labels);
}

function renderDoseTimeChips(target, times, doseDetails) {
  renderTimeChips(target, times, (value) => {
    const index = times.indexOf(value);
    if (index >= 0) times.splice(index, 1);
  }, doseDetails);
}

function addDoseTime(timeSelector, timeOfDaySelector, mealRelationSelector, times, doseDetails, target) {
  const time = $(timeSelector).value;
  if (!time) {
    showStatus("Choose an exact time first.", true);
    return false;
  }
  const timeOfDay = $(timeOfDaySelector).value;
  if (!timeOfDay) {
    showStatus("Choose whether this reminder is for morning, afternoon, or night.", true);
    return false;
  }
  const mealRelation = $(mealRelationSelector).value;
  if (!mealRelation) {
    showStatus("Choose a food instruction or leave it as not specified.", true);
    return false;
  }
  if (!times.includes(time)) times.push(time);
  times.sort();
  doseDetails[time] = { time, time_of_day: timeOfDay, meal_relation: mealRelation };
  renderDoseTimeChips(target, times, doseDetails);
  $(timeSelector).value = "";
  $(timeOfDaySelector).value = "";
  return true;
}

function toggleScheduleFields(typeSelector, weeklySelector, customSelector) {
  $(weeklySelector).hidden = $(typeSelector).value !== "weekly";
  $(customSelector).hidden = $(typeSelector).value !== "custom";
}

function openMedicineForm(id = null, candidate = null) {
  $("#medicineForm").reset();
  $("#medicineId").value = id || "";
  medicineTimes = [];
  medicineDoseDetails = {};
  const medicine = id ? medicines.find((item) => item.id === id) : null;
  $("#medicineFormTitle").textContent = medicine ? "Edit medicine and schedule" : "Add verified medicine";
  $("#medicineName").value = candidate?.name || medicine?.name || "";
  $("#medicineDosage").value = candidate?.dosage || medicine?.dosage || "";
  $("#medicineFrequency").value = candidate?.frequency || medicine?.frequency || "";
  $("#medicineDuration").value = candidate?.duration || medicine?.duration || "";
  $("#medicinePrescriptionId").value = medicine?.prescription_id || (candidate ? prescriptionId : "");
  $("#medicineStartDate").value = medicine?.start_date || todayISO();
  $("#medicineEndDate").value = medicine?.end_date || "";
  $("#medicineScheduleType").value = medicine?.schedule_type || "daily";
  medicineTimes = [...(medicine?.reminder_times || [])];
  medicineDoseDetails = Object.fromEntries(
    (medicine?.dose_details || []).map((detail) => [detail.time, detail]),
  );
  const weekdaySet = new Set(medicine?.weekdays || []);
  [...$("#medicineWeekdays").options].forEach((option) => { option.selected = weekdaySet.has(Number(option.value)); });
  $("#medicineCustomDates").value = (medicine?.custom_dates || []).join(", ");
  $("#medicineConfirm").checked = false;
  $("#medicineFormPanel").hidden = false;
  renderDoseTimeChips("#medicineTimeChips", medicineTimes, medicineDoseDetails);
  toggleScheduleFields("#medicineScheduleType", "#medicineWeekdayField", "#medicineCustomDatesField");
  $("#medicineFormPanel").scrollIntoView({ behavior: "smooth", block: "start" });
}

async function saveMedicine(event) {
  event.preventDefault();
  const id = $("#medicineId").value;
  const scheduleType = $("#medicineScheduleType").value;
  if ($("#medicineTime").value && !addDoseTime(
    "#medicineTime",
    "#medicineTimeOfDay",
    "#medicineMealRelation",
    medicineTimes,
    medicineDoseDetails,
    "#medicineTimeChips",
  )) return;
  const payload = {
    name: $("#medicineName").value.trim(),
    dosage: $("#medicineDosage").value.trim(),
    frequency: $("#medicineFrequency").value.trim(),
    duration: $("#medicineDuration").value.trim(),
    start_date: $("#medicineStartDate").value,
    end_date: $("#medicineEndDate").value,
    schedule_type: scheduleType,
    reminder_times: medicineTimes,
    dose_details: medicineTimes.map((time) => medicineDoseDetails[time]).filter(Boolean),
    weekdays: [...$("#medicineWeekdays").selectedOptions].map((option) => Number(option.value)),
    custom_dates: $("#medicineCustomDates").value.split(",").map((value) => value.trim()).filter(Boolean),
    prescription_id: $("#medicinePrescriptionId").value || null,
    confirmed: $("#medicineConfirm").checked,
    verified: $("#medicineConfirm").checked,
  };
  if (!payload.reminder_times.length) {
    showStatus("Add at least one exact reminder time or keep this medicine unsaved until its schedule is confirmed.", true);
    return;
  }
  if (payload.dose_details.length !== payload.reminder_times.length
      || payload.dose_details.some((detail) => !detail?.time_of_day || !detail?.meal_relation)) {
    showStatus("Choose a time-of-day and food instruction for every reminder time.", true);
    return;
  }
  try {
    await api(id ? `/api/medicines/${id}` : "/api/medicines", {
      method: id ? "PUT" : "POST", body: JSON.stringify(payload),
    });
    $("#medicineFormPanel").hidden = true;
    await Promise.all([loadMedicines(), loadDashboard(), loadReminders()]);
    showStatus("Confirmed medicine and reminder schedule saved.");
  } catch (error) {
    showStatus(error.message, true);
  }
}

async function deleteMedicine(id) {
  if (!window.confirm("Delete this medicine and its reminder history?")) return;
  try {
    await api(`/api/medicines/${id}`, { method: "DELETE" });
    await Promise.all([loadMedicines(), loadDashboard(), loadReminders()]);
    showStatus("Medicine deleted.");
  } catch (error) {
    showStatus(error.message, true);
  }
}

async function loadDashboard() {
  try {
    const dateKey = todayISO();
    const [medicineData, reminderData, historyData, prescriptionData] = await Promise.all([
      api("/api/medicines"),
      api(`/api/reminders?date=${dateKey}`),
      api("/api/history"),
      api("/api/prescriptions"),
    ]);
    medicines = medicineData;
    reminders = reminderData;
    const savedAt = new Date().toISOString();
    await Promise.all([
      offlineCacheSet("medicines", medicines),
      offlineCacheSet("reminders", { date: dateKey, items: reminders }),
      offlineCacheSet("history", historyData),
      offlineCacheSet("prescriptions", prescriptionData),
      offlineCacheSet("savedAt", savedAt),
    ]);
    await setOfflineState(!navigator.onLine, savedAt);
    $("#statMedicines").textContent = medicines.length;
    renderReminders();
    renderMedicines();
    renderDashboardHistoryTable(historyData);
    renderDashboardPrescriptionsList(prescriptionData);
  } catch (error) {
    if (isOfflineError(error)) {
      await restoreOfflineDashboard();
      return;
    }
    showStatus(error.message, true);
  }
}

async function loadHistory() {
  try {
    const [historyData, prescriptionData] = await Promise.all([
      api("/api/history"),
      api("/api/prescriptions"),
    ]);
    await Promise.all([
      offlineCacheSet("history", historyData),
      offlineCacheSet("prescriptions", prescriptionData),
    ]);
    renderHistoryTables(historyData, prescriptionData);
  } catch (error) {
    if (isOfflineError(error)) {
      const [cachedHistory, cachedPrescriptions] = await Promise.all([
        offlineCacheGet("history"),
        offlineCacheGet("prescriptions"),
      ]);
      renderHistoryTables(cachedHistory, cachedPrescriptions);
      await setOfflineState(true);
      return;
    }
    showStatus(error.message, true);
  }
}

async function enablePushNotifications() {
  let foregroundNotificationsEnabled = false;
  try {
    const isAppleMobile = /iPhone|iPad|iPod/i.test(navigator.userAgent)
      || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
    const isInstalledApp = window.matchMedia("(display-mode: standalone)").matches
      || navigator.standalone === true;
    if (isAppleMobile && !isInstalledApp) {
      showStatus("On iPhone or iPad, use Share → Add to Home Screen, open CNR from its icon, then enable alerts. Background web push requires iOS/iPadOS 16.4 or newer.", true);
      return;
    }
    if (!("Notification" in window)) {
      showStatus("This browser cannot show system notifications. In-app reminders appear while this page is open.", true);
      return;
    }
    if (Notification.permission === "denied") {
      throw new Error("Notifications are blocked for this site. Allow them in browser settings; in-app reminders still appear while this page is open.");
    }
    const permission = await Notification.requestPermission();
    if (permission !== "granted") {
      throw new Error("Notification permission was not granted. In-app reminders still appear while this page is open.");
    }
    foregroundNotificationsEnabled = true;
    if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
      showStatus("On-device notifications are enabled while this page is open. Background push is not supported by this browser.", true);
      await loadReminders();
      return;
    }
    const registration = await navigator.serviceWorker.register("/service-worker.js");
    const config = await api("/api/push/config");
    if (!config.enabled) {
      showStatus("On-device notifications are enabled while this page is open. Background push is not configured on this server.", true);
      await loadReminders();
      return;
    }
    let subscription = await registration.pushManager.getSubscription();
    if (!subscription) {
      let publicKey = config.public_key.replace(/-/g, "+").replace(/_/g, "/");
      publicKey += "=".repeat((4 - publicKey.length % 4) % 4);
      const applicationServerKey = Uint8Array.from(
        atob(publicKey),
        (character) => character.charCodeAt(0),
      );
      try {
        subscription = await registration.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey,
        });
      } catch (error) {
        if (error instanceof Error && /push service not available/i.test(error.message)) {
          showStatus("On-device notifications are enabled while this page is open, but this browser's background push service is unavailable.", true);
          await loadReminders();
          return;
        }
        throw error;
      }
    }
    await api("/api/push/subscriptions", {
      method: "POST",
      body: JSON.stringify(subscription),
    });
    showStatus("Background push subscription saved. Delivery still depends on browser and push-service availability.");
    await loadReminders();
  } catch (error) {
    showStatus(
      foregroundNotificationsEnabled
        ? `On-device notifications are enabled while this page is open, but background push could not be enabled: ${error.message}`
        : error.message,
      true,
    );
  }
}

async function lookupCatalogue(event) {
  event.preventDefault();
  try {
    const name = $("#catalogueName").value.trim();
    const result = await api(`/api/medicine-catalog?name=${encodeURIComponent(name)}`);
    $("#catalogueResult").innerHTML = `
      <p><b>Exact matches:</b> ${result.exact_matches.map(escapeHtml).join(", ") || "None"}</p>
      <p><b>Possible matches:</b> ${result.possible_matches.map(escapeHtml).join(", ") || "None"} (not substitutes)</p>`;
  } catch (error) {
    $("#catalogueResult").textContent = error.message;
  }
}

async function sendChat(event) {
  event.preventDefault();
  const input = $("#chatInput");
  const message = input.value.trim();
  if (!message) return;
  const bubble = document.createElement("p");
  bubble.textContent = `You: ${message}`;
  $("#chatMessages").append(bubble);
  input.value = "";
  try {
    const result = await api("/api/chat", { method: "POST", body: JSON.stringify({ message }) });
    const answer = document.createElement("p");
    answer.textContent = `Help: ${result.answer}`;
    $("#chatMessages").append(answer);
  } catch (error) {
    showStatus(error.message, true);
  }
}

async function startCamera() {
  if (!navigator.mediaDevices?.getUserMedia) {
    showStatus(
      window.isSecureContext
        ? "Camera unavailable in this browser; select an image file instead."
        : "Camera access requires HTTPS. Open this site using its secure HTTPS address or select an image file.",
      true,
    );
    return;
  }
  try {
    cameraStream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment" }, audio: false });
    $("#cameraPreview").srcObject = cameraStream;
    $("#cameraPreview").hidden = false;
    $("#cameraActions").hidden = false;
    $("#scanForm").hidden = true;
  } catch (error) {
    showStatus(`Camera access failed: ${error.message}`, true);
  }
}

function stopCamera() {
  cameraStream?.getTracks().forEach((track) => track.stop());
  cameraStream = null;
  $("#cameraPreview").srcObject = null;
  $("#cameraPreview").hidden = true;
  $("#cameraActions").hidden = true;
  $("#scanForm").hidden = false;
}

function captureCameraImage() {
  const video = $("#cameraPreview");
  if (!video.videoWidth) return showStatus("Wait for the camera image, then capture.", true);
  const canvas = document.createElement("canvas");
  canvas.width = video.videoWidth;
  canvas.height = video.videoHeight;
  canvas.getContext("2d").drawImage(video, 0, 0);
  canvas.toBlob((blob) => {
    if (blob) {
      const file = new File([blob], "prescription.jpg", { type: "image/jpeg" });
      const transfer = new DataTransfer();
      transfer.items.add(file);
      $("#prescriptionFile").files = transfer.files;
      $("#scanForm").requestSubmit();
    }
    stopCamera();
  }, "image/jpeg", 0.95);
}

async function init() {
  $("#todayLabel").textContent = new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium", timeZone: "Asia/Kolkata",
  }).format(new Date());
  $("#authForm").addEventListener("submit", submitAuth);
  $("#authModeToggle").addEventListener("click", () => {
    registrationMode = !registrationMode;
    $("#authStatus").textContent = "";
    updateAuthMode();
  });
  $("#logoutButton").addEventListener("click", signOut);
  $$(".nav-link").forEach((button) => button.addEventListener("click", () => navigate(button.dataset.page)));
  $$("[data-go]").forEach((button) => button.addEventListener("click", () => navigate(button.dataset.go)));
  $("#menuToggle").addEventListener("click", () => $("#sidebar").classList.toggle("open"));
  $("#scanForm").addEventListener("submit", scanPrescription);
  $("#cameraButton").addEventListener("click", startCamera);
  $("#captureButton").addEventListener("click", captureCameraImage);
  $("#stopCameraButton").addEventListener("click", stopCamera);
  $("#saveScannedMedicineOnly").addEventListener("click", () => saveScannedMedicine(false));
  $("#saveScannedMedicine").addEventListener("click", () => saveScannedMedicine(true));
  $("#addScheduleTime").addEventListener("click", () => addDoseTime(
    "#scheduleTime",
    "#scheduleTimeOfDay",
    "#scheduleMealRelation",
    scheduleTimes,
    scheduleDoseDetails,
    "#scheduleTimeChips",
  ));
  $("#scheduleType").addEventListener("change", () =>
    toggleScheduleFields("#scheduleType", "#weekdayField", "#customDatesField"));
  $("#scheduleMedicine").addEventListener("change", () => {
    scheduleTimes = [];
    scheduleDoseDetails = {};
    $("#confirmSchedule").checked = false;
    renderDoseTimeChips("#scheduleTimeChips", scheduleTimes, scheduleDoseDetails);
  });
  $("#scannedMedicineRows").addEventListener("input", (event) => {
    const input = event.target.closest("[data-scan-index]");
    if (!input) return;
    const entry = scanEntries[Number(input.dataset.scanIndex)];
    entry[input.dataset.field] = input.value;
    invalidateCandidate(entry);
    const verify = $(`[data-verify="${input.dataset.scanIndex}"]`);
    if (verify) verify.disabled = !entry.name.trim();
  });
  $("#scannedMedicineRows").addEventListener("click", (event) => {
    const edit = event.target.closest("[data-edit]");
    const verify = event.target.closest("[data-verify]");
    const remove = event.target.closest("[data-remove]");
    if (edit) {
      const entry = scanEntries[Number(edit.dataset.edit)];
      entry.editing = !entry.editing;
      if (entry.editing) invalidateCandidate(entry);
      renderCandidateRows();
      return;
    }
    if (verify) {
      verifyCandidate(Number(verify.dataset.verify));
      return;
    }
    if (remove) {
      scanEntries.splice(Number(remove.dataset.remove), 1);
      renderCandidateRows();
    }
  });
  $("#reminderList").addEventListener("click", (event) => {
    const button = event.target.closest("[data-dose-action]");
    if (button) {
      updateDose(Number(button.dataset.doseId), button.dataset.doseAction);
      return;
    }
    const phoneBtn = event.target.closest("[data-reminder-phone]");
    if (phoneBtn) {
      openPhoneReminderDialog(Number(phoneBtn.dataset.reminderPhone), {
        id: Number(phoneBtn.dataset.reminderPhone),
        name: phoneBtn.dataset.reminderName,
        dose_time: phoneBtn.dataset.reminderTime,
        dosage: phoneBtn.dataset.reminderDosage,
      });
    }
  });
  $("#dashboardUpcoming").addEventListener("click", (event) => {
    const phoneBtn = event.target.closest("[data-reminder-phone]");
    if (phoneBtn) {
      openPhoneReminderDialog(Number(phoneBtn.dataset.reminderPhone), {
        id: Number(phoneBtn.dataset.reminderPhone),
        name: phoneBtn.dataset.reminderName,
        dose_time: phoneBtn.dataset.reminderTime,
        dosage: phoneBtn.dataset.reminderDosage,
      });
    }
  });
  $("#closePhoneReminderDialog").addEventListener("click", closePhoneReminderDialog);
  $("#cancelPhoneReminderDialog").addEventListener("click", closePhoneReminderDialog);
  $("#addPhoneReminderTime").addEventListener("click", addPhoneTimeFromInput);
  $("#phoneReminderForm").addEventListener("submit", handlePhoneReminderSubmit);
  $("#phoneReminderRepeat").addEventListener("change", () => {
    $("#phoneReminderDaysField").hidden = $("#phoneReminderRepeat").value !== "weekly";
    updatePhoneReminderLinks();
  });
  $("#phoneReminderStartDate").addEventListener("change", updatePhoneReminderLinks);
  $("#phoneReminderEndDate").addEventListener("change", updatePhoneReminderLinks);
  $$('input[name="phoneReminderDay"]').forEach((checkbox) => {
    checkbox.addEventListener("change", updatePhoneReminderLinks);
  });
  window.addEventListener("offline", () => {
    setOfflineState(true);
    if (authUser) restoreOfflineDashboard();
  });
  window.addEventListener("online", () => {
    setOfflineState(false);
    if (authUser) {
      showStatus("Back online — refreshing your medicine data.");
      loadDashboard();
      loadMedicines();
    }
  });
  $("#medicineScheduleType").addEventListener("change", () =>
    toggleScheduleFields("#medicineScheduleType", "#medicineWeekdayField", "#medicineCustomDatesField"));
  $("#addMedicineTime").addEventListener("click", () => addDoseTime(
    "#medicineTime",
    "#medicineTimeOfDay",
    "#medicineMealRelation",
    medicineTimes,
    medicineDoseDetails,
    "#medicineTimeChips",
  ));
  $("#medicineForm").addEventListener("submit", saveMedicine);
  $("#addManualMedicine").addEventListener("click", () => openMedicineForm());
  $("#closeMedicineForm").addEventListener("click", () => { $("#medicineFormPanel").hidden = true; });
  $("#cancelMedicineForm").addEventListener("click", () => { $("#medicineFormPanel").hidden = true; });
  $("#pushButton").addEventListener("click", enablePushNotifications);
  $("#viewReminderAlert").addEventListener("click", () => {
    $("#reminderAlert").hidden = true;
    navigate("reminders");
  });
  $("#dismissReminderAlert").addEventListener("click", () => {
    $("#reminderAlert").hidden = true;
  });
  $("#catalogueForm").addEventListener("submit", lookupCatalogue);
  $("#chatForm").addEventListener("submit", sendChat);
  $("#chatMessages").textContent = "Ask about using the app. For prescription interpretation, contact your pharmacist or prescriber.";
  $("#scheduleStartDate").value = todayISO();
  $("#medicineStartDate").value = todayISO();
  if ("serviceWorker" in navigator) {
    try {
      await navigator.serviceWorker.register("/service-worker.js");
    } catch (error) {
      console.warn("Service worker registration failed:", error);
    }
  }
  await setOfflineState(!navigator.onLine);
  await updateAuthState();
}

init();
