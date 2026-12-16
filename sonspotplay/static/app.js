// SonSpotPlay player page: polls /status.json and posts controls back.
// Everything the bridge sends is put on the page with textContent, never as HTML.
"use strict";

const $ = (id) => document.getElementById(id);
const el = {
  player: $("player"), glow: document.querySelector(".glow"), img: $("art-img"),
  device: $("device"), room: $("room-text"), title: $("track-title"),
  artist: $("track-artist"), album: $("track-album"), hint: $("hint"),
  prev: $("btn-prev"), play: $("btn-play"), next: $("btn-next"), playIcon: $("play-icon"),
  volRow: $("volume-row"), vol: $("volume"), volOut: $("volume-out"), volNote: $("volume-note"),
  feedback: $("feedback"), rows: $("rows"), offline: $("offline"),
};

const POLL_MS = 2000;
let status = null;
let failures = 0;
let timer = null;
let holdVolumeUntil = 0;   // keep the slider where the user left it while the speaker catches up
let holdPlayUntil = 0;     // same for the play/pause button
let optimisticPlaying = null;

// ------------------------------------------------------------------ polling

async function poll() {
  clearTimeout(timer);
  try {
    const res = await fetch("/status.json", { cache: "no-store" });
    if (!res.ok) throw new Error(String(res.status));
    status = await res.json();
    failures = 0;
    setOffline(false);
    render(status);
  } catch {
    failures += 1;
    if (failures >= 2) setOffline(true);
  }
  if (!document.hidden) {
    const delay = failures ? Math.min(POLL_MS * 2 ** failures, 15000) : POLL_MS;
    timer = setTimeout(poll, delay);
  }
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) clearTimeout(timer);
  else poll();
});

function setOffline(off) {
  el.offline.hidden = !off;
  document.body.classList.toggle("is-offline", off);
}

// ------------------------------------------------------------------ render

function isPlaying(s) {
  return s.active && (s.status === "playing" || s.status === "buffering");
}

function render(s) {
  el.device.textContent = s.device_name || "";
  const t = s.track_info || {};
  const hasTrack = Boolean(s.active && t.title);
  let playing = isPlaying(s);
  if (optimisticPlaying !== null && Date.now() < holdPlayUntil) playing = optimisticPlaying;
  else optimisticPlaying = null;

  el.player.dataset.state = !s.active ? "idle" : playing ? "playing" : "paused";

  // room line
  const room = s.room || "the speaker";
  el.room.textContent = !s.active ? room
    : playing ? `Playing on ${room}` : `Paused on ${room}`;

  // track or the way in
  if (hasTrack) {
    el.title.textContent = t.title;
    el.artist.textContent = t.artist || "";
    el.album.textContent = t.album || "";
    el.hint.hidden = true;
  } else {
    el.title.textContent = s.soloist_connected ? "Nothing playing" : "Spotify isn't connected";
    el.artist.textContent = "";
    el.album.textContent = "";
    el.hint.textContent = s.soloist_connected
      ? `In Spotify, tap the devices icon and choose ${s.device_name || "this bridge"}.`
      : "The bridge can't talk to its Spotify client. It restarts on its own; if this stays, check the Spotify client row below.";
    el.hint.hidden = false;
  }
  setArt(hasTrack ? t.image_url : null);

  // transport
  const canControl = Boolean(s.soloist_connected && s.active);
  el.prev.disabled = el.next.disabled = el.play.disabled = !canControl;
  el.playIcon.setAttribute("href", playing ? "#i-pause" : "#i-play");
  el.play.setAttribute("aria-label", playing ? "Pause" : "Play");

  // volume: only in sync mode, where the Spotify slider drives the speaker
  const sync = s.volume_mode === "sync";
  el.volRow.hidden = !sync;
  el.volNote.hidden = sync;
  const volOk = sync && canControl && typeof s.spotify_volume === "number";
  el.vol.disabled = !volOk;
  el.volRow.classList.toggle("is-disabled", !volOk);
  if (volOk && Date.now() > holdVolumeUntil) setVolumeUI(s.spotify_volume);

  renderHealth(s);
}

function setArt(url) {
  const safe = typeof url === "string" && /^(https:\/\/|\/)/.test(url) ? url : null;
  el.player.classList.toggle("has-art", Boolean(safe));
  if (!safe) {
    el.img.hidden = true;
    el.img.removeAttribute("src");
    el.glow.style.removeProperty("--art");
    return;
  }
  if (el.img.getAttribute("src") !== safe) {
    el.img.src = safe;
    el.glow.style.setProperty("--art", `url(${JSON.stringify(safe)})`);
  }
  el.img.hidden = false;
}

function setVolumeUI(v) {
  el.vol.value = String(v);
  el.volOut.textContent = String(v);
  el.vol.style.setProperty("--fill", `${v}%`);
}

// ------------------------------------------------------------------ health list

function ago(seconds) {
  if (seconds < 5) return "just now";
  if (seconds < 90) return `${Math.round(seconds)} s ago`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} min ago`;
  if (seconds < 129600) return `${Math.round(seconds / 3600)} h ago`;
  return `${Math.round(seconds / 86400)} days ago`;
}

function duration(seconds) {
  if (seconds < 3600) return `${Math.max(1, Math.round(seconds / 60))} min`;
  if (seconds < 172800) return `${Math.round(seconds / 3600)} hours`;
  return `${Math.round(seconds / 86400)} days`;
}

function healthRows(s) {
  const now = s.now || Date.now() / 1000;
  const rows = [];

  rows.push(s.soloist_connected
    ? ["Spotify Connect", s.active ? "In use" : "Ready to pick", null]
    : ["Spotify Connect", "Not connected", "bad"]);

  const lastOk = s.sonos_last_ok;
  const speakerAge = lastOk ? now - lastOk : null;
  rows.push(["Speaker", s.room || "Not set",
    s.streaming && speakerAge !== null && speakerAge > 60 ? "warn" : null,
    lastOk ? `Last answered ${ago(speakerAge)}` : "Not reached yet"]);

  if (s.streaming) {
    const n = s.listeners || 0;
    rows.push(["Stream", n ? `${n} speaker${n === 1 ? "" : "s"} listening` : "Waiting for the speaker",
      n ? null : "warn", `${s.bitrate_kbps || "?"} kbps MP3`]);
  } else {
    rows.push(["Stream", "Off", null]);
  }

  rows.push(["Volume", s.volume_mode === "sync" ? "Follows Spotify" : "Set in the Sonos app", null]);

  const b = s.soloist_build || {};
  if (!b.installed) rows.push(["Spotify client", "Not installed", "bad"]);
  else if (typeof b.days_left === "number") {
    const d = Math.floor(b.days_left);
    rows.push(["Spotify client",
      d < 0 ? "Expired" : `${d} day${d === 1 ? "" : "s"} left`,
      d < 0 ? "bad" : d < 14 ? "warn" : null,
      b.version ? `Version ${b.version}` : null]);
  } else rows.push(["Spotify client", "Installed", null, b.version ? `Version ${b.version}` : null]);

  if (typeof s.uptime_s === "number") rows.push(["Running for", duration(s.uptime_s), null]);

  if (s.last_error) {
    const age = s.last_error_at ? now - s.last_error_at : null;
    rows.push(["Last problem", s.last_error, age !== null && age < 3600 ? "warn" : null,
      age !== null ? ago(age) : null]);
  } else rows.push(["Last problem", "None", null]);

  return rows;
}

function renderHealth(s) {
  const frag = document.createDocumentFragment();
  for (const [label, value, tone, detail] of healthRows(s)) {
    const row = document.createElement("div");
    row.className = "row";
    if (tone) row.dataset.tone = tone;
    const dt = document.createElement("dt");
    dt.textContent = label;
    const dd = document.createElement("dd");
    dd.append(value);
    if (detail) {
      const small = document.createElement("small");
      small.textContent = detail;
      dd.append(small);
    }
    row.append(dt, dd);
    frag.append(row);
  }
  el.rows.replaceChildren(frag);
}

// ------------------------------------------------------------------ controls

async function post(path, body) {
  try {
    const res = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    if (res.status === 409) {
      say(`Spotify didn't take that. Check ${status?.device_name || "the bridge"} is still picked in Spotify.`);
      return false;
    }
    if (!res.ok) { say("The bridge refused that. Reload the page and try again."); return false; }
    say("");
    return true;
  } catch {
    say("Can't reach the bridge.");
    return false;
  } finally {
    setTimeout(poll, 400);
  }
}

function say(text) { el.feedback.textContent = text; }

el.play.addEventListener("click", () => {
  const wasPlaying = el.player.dataset.state === "playing";
  optimisticPlaying = !wasPlaying;
  holdPlayUntil = Date.now() + 2500;
  el.playIcon.setAttribute("href", wasPlaying ? "#i-play" : "#i-pause");
  el.play.setAttribute("aria-label", wasPlaying ? "Play" : "Pause");
  post(`/api/control/${wasPlaying ? "pause" : "play"}`).then((ok) => {
    if (!ok) { optimisticPlaying = null; holdPlayUntil = 0; }
  });
});
el.next.addEventListener("click", () => post("/api/control/next"));
el.prev.addEventListener("click", () => post("/api/control/previous"));

let volTimer = null;
el.vol.addEventListener("input", () => {
  const v = Number(el.vol.value);
  setVolumeUI(v);
  holdVolumeUntil = Date.now() + 3000;
  clearTimeout(volTimer);
  volTimer = setTimeout(() => post("/api/volume", { volume: v }), 180);
});

poll();
