// ── CONFIG ─────────────────────────────────────────────────────────────
const SUPABASE_URL = "https://thhxosttshnwsebwpcyz.supabase.co";
const SUPABASE_ANON_KEY = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6InRoaHhvc3R0c2hud3NlYndwY3l6Iiwicm9sZSI6ImFub24iLCJpYXQiOjE3NzkzMDY1NzUsImV4cCI6MjA5NDg4MjU3NX0.5I5MWZePNfrpEUShw2R9MiHUEMrqo0N3ppR210nSHMg";
const BUCKET = "score-images";
// ───────────────────────────────────────────────────────────────────────

const DIFFICULTIES = {
  maimai: ["Basic", "Advanced", "Expert", "Master", "Re:Master", "Utage"],
  sdvx:   ["BSC", "ADV", "EXH", "MXM", "VER"],
  taiko:  ["Kantan", "Futsuu", "Muzukashii", "Oni", "Ura"],
};

const TOKEN_KEY = "rs_session";

// ── Plain HTTP layer (no SDK) ──────────────────────────────────────────
function getSession() {
  try { return JSON.parse(localStorage.getItem(TOKEN_KEY) || "null"); }
  catch { return null; }
}
function setSession(s) {
  if (s) localStorage.setItem(TOKEN_KEY, JSON.stringify(s));
  else localStorage.removeItem(TOKEN_KEY);
}

function authHeaders(extra = {}) {
  const s = getSession();
  return {
    apikey: SUPABASE_ANON_KEY,
    Authorization: `Bearer ${s?.access_token || SUPABASE_ANON_KEY}`,
    ...extra,
  };
}

async function api(method, path, { body, headers, signal } = {}) {
  const url = path.startsWith("http") ? path : `${SUPABASE_URL}${path}`;
  const res = await fetch(url, {
    method,
    headers: authHeaders(headers),
    body,
    signal,
  });
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    let msg = text;
    try { msg = JSON.parse(text).message || JSON.parse(text).error || text; } catch {}
    throw new Error(`${res.status} ${res.statusText}: ${msg || "(no body)"}`);
  }
  if (res.status === 204) return null;
  const ct = res.headers.get("content-type") || "";
  return ct.includes("application/json") ? res.json() : res.text();
}

function withTimeout(promise, ms, label) {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), ms);
  return Promise.race([
    promise(ctl.signal).finally(() => clearTimeout(timer)),
    new Promise((_, reject) =>
      setTimeout(() => reject(new Error(`${label} timed out after ${ms / 1000}s`)), ms + 100)
    ),
  ]);
}

async function login(email, password) {
  const data = await api("POST", "/auth/v1/token?grant_type=password", {
    body: JSON.stringify({ email, password }),
    headers: { "Content-Type": "application/json" },
  });
  setSession(data);
  return data;
}

async function logout() {
  const s = getSession();
  if (s) {
    try {
      await api("POST", "/auth/v1/logout", { headers: { "Content-Type": "application/json" } });
    } catch {}
  }
  setSession(null);
}

async function uploadObject(path, file, signal) {
  const url = `${SUPABASE_URL}/storage/v1/object/${BUCKET}/${path}`;
  const res = await fetch(url, {
    method: "POST",
    headers: {
      ...authHeaders({ "Content-Type": file.type || "application/octet-stream", "Cache-Control": "3600" }),
    },
    body: file,
    signal,
  });
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    throw new Error(`Storage ${res.status}: ${text || res.statusText}`);
  }
  return path;
}

async function deleteObject(path) {
  const url = `${SUPABASE_URL}/storage/v1/object/${BUCKET}/${path}`;
  await fetch(url, { method: "DELETE", headers: authHeaders() });
}

function publicUrl(path) {
  return `${SUPABASE_URL}/storage/v1/object/public/${BUCKET}/${path}`;
}

async function insertScore(row) {
  return api("POST", "/rest/v1/scores", {
    body: JSON.stringify(row),
    headers: { "Content-Type": "application/json", Prefer: "return=representation" },
  });
}
async function selectScores(game) {
  const params = new URLSearchParams({
    select: "*",
    game: `eq.${game}`,
    order: "played_at.desc,created_at.desc",
  });
  return api("GET", `/rest/v1/scores?${params}`);
}
async function updateScore(id, patch) {
  return api("PATCH", `/rest/v1/scores?id=eq.${encodeURIComponent(id)}`, {
    body: JSON.stringify(patch),
    headers: { "Content-Type": "application/json" },
  });
}
async function deleteScore(id) {
  return api("DELETE", `/rest/v1/scores?id=eq.${encodeURIComponent(id)}`);
}

// ── DOM helpers ────────────────────────────────────────────────────────
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

const authStatus = $("#auth-status");
const loginBtn = $("#login-btn");
const logoutBtn = $("#logout-btn");
const loginDialog = $("#login-dialog");
const loginForm = $("#login-form");
const loginError = $("#login-error");

const editDialog = $("#edit-dialog");
const editForm = $("#edit-form");
const editDifficulty = $("#edit-difficulty");
const editError = $("#edit-error");
const editCancel = $("#edit-cancel");
const editDelete = $("#edit-delete");

let isAuthed = false;
let currentEdit = null;

const orNull = (v) => {
  const s = (v ?? "").toString().trim();
  return s === "" ? null : s;
};

function showStatus(form, msg, isError = false) {
  let el = form.querySelector(".upload-status");
  if (!el) {
    el = document.createElement("p");
    el.className = "upload-status";
    el.style.gridColumn = "1 / -1";
    el.style.margin = "0";
    form.appendChild(el);
  }
  el.textContent = msg;
  el.style.color = isError ? "#ff7a7a" : "var(--muted)";
}

function escapeHtml(str) {
  return String(str).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function toDateInputValue(d) {
  const yyyy = d.getFullYear();
  const mm = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  return `${yyyy}-${mm}-${dd}`;
}

// ── Auth UI ────────────────────────────────────────────────────────────
function refreshAuthUI() {
  const s = getSession();
  const user = s?.user ?? null;
  isAuthed = !!user;
  if (user) {
    authStatus.textContent = user.email;
    loginBtn.hidden = true;
    logoutBtn.hidden = false;
    $$(".upload-form").forEach((f) => (f.hidden = false));
  } else {
    authStatus.textContent = "viewing as guest";
    loginBtn.hidden = false;
    logoutBtn.hidden = true;
    $$(".upload-form").forEach((f) => (f.hidden = true));
  }
  ["maimai", "sdvx", "taiko"].forEach(loadScores);
}

loginBtn.addEventListener("click", () => {
  loginError.textContent = "";
  loginDialog.showModal();
});

logoutBtn.addEventListener("click", async () => {
  await logout();
  refreshAuthUI();
});

loginForm.addEventListener("submit", async (e) => {
  if (e.submitter?.value !== "submit") return;
  e.preventDefault();
  const fd = new FormData(loginForm);
  loginError.textContent = "Signing in…";
  try {
    await login(fd.get("email"), fd.get("password"));
  } catch (err) {
    loginError.textContent = err.message;
    return;
  }
  loginDialog.close();
  loginForm.reset();
  refreshAuthUI();
});

// ── Tab switching ──────────────────────────────────────────────────────
$$(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    const game = tab.dataset.game;
    $$(".tab").forEach((t) => t.classList.toggle("active", t === tab));
    $$(".panel").forEach((p) =>
      p.classList.toggle("active", p.dataset.game === game)
    );
  });
});

// ── Date autofill from file mtime ──────────────────────────────────────
$$('.upload-form input[name="image"]').forEach((input) => {
  input.addEventListener("change", () => {
    const file = input.files?.[0];
    if (!file) return;
    const form = input.closest("form");
    const dateInput = form.querySelector('input[name="played_at"]');
    if (dateInput.value) return;
    dateInput.value = toDateInputValue(new Date(file.lastModified));
  });
});

// ── Client-side image compression ──────────────────────────────────────
async function compressImage(file, { maxDim = 1600, quality = 0.82 } = {}) {
  if (!file.type.startsWith("image/")) return file;
  if (file.size < 400 * 1024) return file;

  const bitmap = await createImageBitmap(file).catch(() => null);
  if (!bitmap) return file;

  const scale = Math.min(1, maxDim / Math.max(bitmap.width, bitmap.height));
  const w = Math.round(bitmap.width * scale);
  const h = Math.round(bitmap.height * scale);

  const canvas = document.createElement("canvas");
  canvas.width = w;
  canvas.height = h;
  canvas.getContext("2d").drawImage(bitmap, 0, 0, w, h);
  bitmap.close?.();

  const blob = await new Promise((res) => canvas.toBlob(res, "image/jpeg", quality));
  if (!blob || blob.size >= file.size) return file;
  return new File([blob], file.name.replace(/\.\w+$/, "") + ".jpg", {
    type: "image/jpeg",
    lastModified: file.lastModified,
  });
}

// ── Upload ─────────────────────────────────────────────────────────────
$$(".upload-form").forEach((form) => {
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const game = form.dataset.game;
    const fd = new FormData(form);
    let file = fd.get("image");
    if (!(file instanceof File) || file.size === 0) {
      showStatus(form, "Please pick an image first.", true);
      return;
    }

    const submitBtn = form.querySelector("button[type=submit]");
    submitBtn.disabled = true;

    submitBtn.textContent = "Compressing…";
    showStatus(form, `Compressing (${(file.size / 1024).toFixed(0)} KB)…`);
    try {
      file = await compressImage(file);
    } catch {
      showStatus(form, "Compression failed, sending original.", true);
    }

    submitBtn.textContent = "Uploading…";
    showStatus(form, `Uploading (${(file.size / 1024).toFixed(0)} KB)…`);

    const ext = (file.name.split(".").pop() || "jpg").toLowerCase();
    const path = `${game}/${Date.now()}-${Math.random().toString(36).slice(2, 8)}.${ext}`;

    try {
      await withTimeout((signal) => uploadObject(path, file, signal), 60000, "Upload");
      await insertScore({
        game,
        song_title: orNull(fd.get("song_title")),
        difficulty: orNull(fd.get("difficulty")),
        score: orNull(fd.get("score")),
        grade: orNull(fd.get("grade")),
        played_at: fd.get("played_at"),
        image_path: path,
      });
      form.reset();
      showStatus(form, "Uploaded.");
      loadScores(game);
    } catch (err) {
      showStatus(form, "Failed: " + err.message, true);
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = "Upload";
    }
  });
});

// ── Render scores ──────────────────────────────────────────────────────
async function loadScores(game) {
  const container = $(`.scores[data-game="${game}"]`);
  container.innerHTML = "<p style='color:var(--muted)'>Loading…</p>";
  let data;
  try {
    data = await selectScores(game);
  } catch (err) {
    container.innerHTML = `<p class="error">${escapeHtml(err.message)}</p>`;
    return;
  }
  if (!data.length) {
    container.innerHTML = "<p style='color:var(--muted)'>No scores yet.</p>";
    return;
  }
  container.innerHTML = data
    .map((s) => {
      const title = s.song_title || "(untitled)";
      const tags = [
        s.difficulty ? `<span class="difficulty">${escapeHtml(s.difficulty)}</span>` : "",
        s.grade ? `<span class="grade">${escapeHtml(s.grade)}</span>` : "",
      ].filter(Boolean).join("");
      const subParts = [s.score, s.played_at].filter(Boolean).map(escapeHtml).join(" · ");
      return `
        <article class="score-card" data-id="${s.id}">
          ${isAuthed ? '<span class="edit-hint">tap to edit</span>' : ""}
          <img src="${publicUrl(s.image_path)}" alt="${escapeHtml(title)}" loading="lazy" />
          <div class="meta">
            <div class="title">${escapeHtml(title)}</div>
            ${tags ? `<div class="tags">${tags}</div>` : ""}
            <div class="sub">${subParts}</div>
          </div>
        </article>`;
    })
    .join("");

  if (isAuthed) {
    $$(".score-card", container).forEach((card) => {
      card.addEventListener("click", () => {
        const row = data.find((d) => d.id === card.dataset.id);
        if (row) openEdit(row);
      });
    });
  }
}

// ── Edit dialog ────────────────────────────────────────────────────────
function openEdit(row) {
  currentEdit = row;
  editError.textContent = "";
  editDifficulty.innerHTML =
    '<option value="">Difficulty (optional)…</option>' +
    DIFFICULTIES[row.game].map((d) => `<option>${d}</option>`).join("");
  editForm.song_title.value = row.song_title || "";
  editDifficulty.value = row.difficulty || "";
  editForm.score.value = row.score || "";
  editForm.grade.value = row.grade || "";
  editForm.played_at.value = row.played_at || "";
  editDialog.showModal();
}

editCancel.addEventListener("click", () => editDialog.close());

editForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!currentEdit) return;
  const fd = new FormData(editForm);
  try {
    await updateScore(currentEdit.id, {
      song_title: orNull(fd.get("song_title")),
      difficulty: orNull(fd.get("difficulty")),
      score: orNull(fd.get("score")),
      grade: orNull(fd.get("grade")),
      played_at: fd.get("played_at"),
    });
  } catch (err) {
    editError.textContent = err.message;
    return;
  }
  const game = currentEdit.game;
  editDialog.close();
  currentEdit = null;
  loadScores(game);
});

editDelete.addEventListener("click", async () => {
  if (!currentEdit) return;
  if (!confirm("Delete this score? This cannot be undone.")) return;
  const game = currentEdit.game;
  const path = currentEdit.image_path;
  try {
    await deleteScore(currentEdit.id);
    deleteObject(path).catch(() => {});
  } catch (err) {
    editError.textContent = err.message;
    return;
  }
  editDialog.close();
  currentEdit = null;
  loadScores(game);
});

// ── Init ───────────────────────────────────────────────────────────────
refreshAuthUI();
