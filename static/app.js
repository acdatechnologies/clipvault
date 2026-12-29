const form = document.getElementById("download-form");
const urlInput = document.getElementById("url-input");
const pasteBtn = document.getElementById("paste-btn");
const clearBtn = document.getElementById("clear-btn");
const submitBtn = document.getElementById("submit-btn");
const btnLabel = submitBtn.querySelector(".btn-label");
const spinner = submitBtn.querySelector(".spinner");
const detectedBadge = document.getElementById("detected-badge");
const loadingSkeleton = document.getElementById("loading-skeleton");
const statusBanner = document.getElementById("status-banner");
const resultCard = document.getElementById("result-card");
const resultThumb = document.getElementById("result-thumb");
const resultDuration = document.getElementById("result-duration");
const resultPlatform = document.getElementById("result-platform");
const resultTitle = document.getElementById("result-title");
const resultUploader = document.getElementById("result-uploader");
const resultSource = document.getElementById("result-source");
const formatList = document.getElementById("format-list");
const videoCount = document.getElementById("video-count");
const audioCount = document.getElementById("audio-count");
const imageCount = document.getElementById("image-count");
const tabBtns = document.querySelectorAll(".tab-btn");
const pills = document.querySelectorAll(".pill");
const themeToggle = document.getElementById("theme-toggle");
const historySection = document.getElementById("history-section");
const historyChips = document.getElementById("history-chips");
const clearHistoryBtn = document.getElementById("clear-history");

const PLACEHOLDERS = {
  all: "Paste a YouTube, Instagram, Pinterest, or any media link...",
  youtube: "Paste a YouTube video or Shorts link...",
  instagram: "Paste an Instagram Reel, Story, or post link...",
  pinterest: "Paste a Pinterest video or image pin link...",
};

let currentData = null;
let activeTab = "video";

// Theme persistence
const savedTheme = localStorage.getItem("clipvault_theme") || "light";
document.documentElement.setAttribute("data-theme", savedTheme);

themeToggle.addEventListener("click", () => {
  const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", next);
  localStorage.setItem("clipvault_theme", next);
});

function selectPlatform(key) {
  pills.forEach((p) => p.classList.toggle("active", (p.dataset.platform || "all") === key));
  urlInput.placeholder = PLACEHOLDERS[key] || PLACEHOLDERS.all;
  urlInput.focus();
}

// Platform pill selection
pills.forEach((pill) => {
  pill.addEventListener("click", () => {
    selectPlatform(pill.dataset.platform || "all");
  });
});

// Clicking Supported Platform cards jumps to hero and selects that platform
document.querySelectorAll("[data-select-platform]").forEach((card) => {
  card.addEventListener("click", () => {
    selectPlatform(card.dataset.selectPlatform || "all");
    window.scrollTo({ top: 0, behavior: "smooth" });
  });
});

function detectBadge(url) {
  const lower = (url || "").toLowerCase();
  detectedBadge.className = "detected-badge";
  if (lower.includes("youtube.com") || lower.includes("youtu.be")) {
    detectedBadge.textContent = "YT";
    detectedBadge.classList.add("yt");
  } else if (lower.includes("instagram.com") || lower.includes("instagr.am")) {
    detectedBadge.textContent = "IG";
    detectedBadge.classList.add("ig");
  } else if (lower.includes("pinterest.") || lower.includes("pin.it")) {
    detectedBadge.textContent = "PIN";
    detectedBadge.classList.add("pin");
  } else if (lower.includes("tiktok.com")) {
    detectedBadge.textContent = "TT";
  } else if (lower.includes("x.com") || lower.includes("twitter.com")) {
    detectedBadge.textContent = "X";
  } else {
    detectedBadge.textContent = "URL";
  }
}

urlInput.addEventListener("input", () => {
  const val = urlInput.value.trim();
  clearBtn.classList.toggle("hidden", !val);
  detectBadge(val);
});

clearBtn.addEventListener("click", () => {
  urlInput.value = "";
  clearBtn.classList.add("hidden");
  detectBadge("");
  hideError();
  urlInput.focus();
});

pasteBtn.addEventListener("click", async () => {
  try {
    const text = await navigator.clipboard.readText();
    if (text) {
      urlInput.value = text.trim();
      clearBtn.classList.remove("hidden");
      detectBadge(urlInput.value);
      urlInput.focus();
    }
  } catch {
    showError("Clipboard access was blocked by the browser. Please paste with Ctrl+V.");
  }
});

function showError(msg) {
  statusBanner.textContent = msg;
  statusBanner.classList.remove("hidden");
}

function hideError() {
  statusBanner.classList.add("hidden");
  statusBanner.textContent = "";
}

function setLoading(loading) {
  submitBtn.disabled = loading;
  btnLabel.textContent = loading ? "Fetching..." : "Download";
  spinner.classList.toggle("hidden", !loading);
  loadingSkeleton.classList.toggle("hidden", !loading);
}

function renderFormats() {
  if (!currentData) return;
  formatList.innerHTML = "";

  let items = [];
  if (activeTab === "video") items = currentData.video_formats || [];
  else if (activeTab === "audio") items = currentData.audio_formats || [];
  else items = currentData.images || [];

  if (!items.length) {
    formatList.innerHTML = `<div class="empty-formats">No ${activeTab} formats available for this link. Try another tab.</div>`;
    return;
  }

  items.forEach((item) => {
    const row = document.createElement("div");
    row.className = "format-row";

    const info = document.createElement("div");
    info.className = "format-info";

    const quality = document.createElement("span");
    quality.className = "quality-pill";
    quality.textContent = item.quality || item.label || "Standard";

    const ext = document.createElement("span");
    ext.className = "ext-pill";
    ext.textContent = (item.ext || "mp4").toUpperCase();

    info.appendChild(quality);
    info.appendChild(ext);

    if (item.filesize) {
      const size = document.createElement("span");
      size.className = "size-text";
      size.textContent = item.filesize;
      info.appendChild(size);
    }

    if (activeTab === "video" && item.has_audio === false) {
      const mutedNote = document.createElement("span");
      mutedNote.className = "size-text";
      mutedNote.textContent = "(video only)";
      info.appendChild(mutedNote);
    }

    const dlBtn = document.createElement("a");
    dlBtn.className = "dl-action";
    let dlMode = "media";
    if (activeTab === "images") dlMode = "image";
    else if (item.extract_mp3 && item.direct_url) dlMode = "mp3_direct";
    else if (item.extract_mp3) dlMode = "mp3";
    else if (item.direct_url && item.audio_url) dlMode = "merge_direct";
    else if (item.direct_url) dlMode = "direct";

    const params = new URLSearchParams({
      url: activeTab === "images" ? item.url : (item.direct_url || item.source_url || currentData.webpage_url),
      mode: dlMode,
      title: currentData.title || "clipvault_media",
      ext: item.ext || "mp4",
    });
    if (item.audio_url) params.set("audio_url", item.audio_url);
    if (item.format_id) params.set("format_id", item.format_id);

    dlBtn.href = `/api/download?${params.toString()}`;
    dlBtn.setAttribute("download", "");
    dlBtn.innerHTML = `
      <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round">
        <path d="M12 3v12" />
        <path d="m7 11 5 5 5-5" />
        <path d="M5 20h14" />
      </svg>
      <span>Download</span>
    `;
    dlBtn.addEventListener("click", () => {
      const label = dlBtn.querySelector("span");
      if (label) {
        label.textContent = "Preparing...";
        setTimeout(() => { label.textContent = "Download"; }, 5000);
      }
    });

    row.appendChild(info);
    row.appendChild(dlBtn);
    formatList.appendChild(row);
  });
}

tabBtns.forEach((btn) => {
  btn.addEventListener("click", () => {
    tabBtns.forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    activeTab = btn.dataset.tab;
    renderFormats();
  });
});

function saveHistory(url, title) {
  const list = JSON.parse(localStorage.getItem("clipvault_history") || "[]");
  const filtered = list.filter((item) => item.url !== url);
  filtered.unshift({ url, title: title || url });
  localStorage.setItem("clipvault_history", JSON.stringify(filtered.slice(0, 6)));
  renderHistory();
}

function renderHistory() {
  const list = JSON.parse(localStorage.getItem("clipvault_history") || "[]");
  historySection.classList.toggle("hidden", !list.length);
  historyChips.innerHTML = "";
  list.forEach((item) => {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "history-chip";
    chip.textContent = item.title;
    chip.title = item.url;
    chip.addEventListener("click", () => {
      urlInput.value = item.url;
      clearBtn.classList.remove("hidden");
      detectBadge(item.url);
      form.dispatchEvent(new Event("submit"));
    });
    historyChips.appendChild(chip);
  });
}

clearHistoryBtn.addEventListener("click", () => {
  localStorage.removeItem("clipvault_history");
  renderHistory();
});

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const url = urlInput.value.trim();
  if (!url) {
    showError("Please paste a valid media URL first.");
    return;
  }

  hideError();
  setLoading(true);
  resultCard.classList.add("hidden");

  try {
    const res = await fetch("/api/info", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    });
    const rawText = await res.text();
    let data;
    try {
      data = JSON.parse(rawText);
    } catch {
      throw new Error(
        res.status >= 500
          ? "Server is waking up or busy (502/504). Please wait a few seconds and try again."
          : "Unexpected non-JSON response from server. Please try again."
      );
    }
    if (!res.ok) {
      throw new Error(data.detail || "Unable to fetch media info.");
    }

    currentData = data;
    resultTitle.textContent = data.title || "Media";
    resultUploader.textContent = data.uploader ? `By ${data.uploader}` : "";
    resultSource.href = data.webpage_url || url;
    resultPlatform.textContent = (data.platform || "media").toUpperCase();

    if (data.thumbnail) {
      resultThumb.src = data.thumbnail;
      resultThumb.classList.remove("hidden");
    } else {
      resultThumb.removeAttribute("src");
    }

    if (data.duration) {
      resultDuration.textContent = data.duration;
      resultDuration.classList.remove("hidden");
    } else {
      resultDuration.classList.add("hidden");
    }

    const vLen = (data.video_formats || []).length;
    const aLen = (data.audio_formats || []).length;
    const iLen = (data.images || []).length;
    videoCount.textContent = vLen;
    audioCount.textContent = aLen;
    imageCount.textContent = iLen;

    // Auto-select best tab (e.g. images for Pinterest image pins)
    if (vLen > 0) activeTab = "video";
    else if (aLen > 0) activeTab = "audio";
    else activeTab = "images";

    tabBtns.forEach((b) => b.classList.toggle("active", b.dataset.tab === activeTab));
    renderFormats();
    resultCard.classList.remove("hidden");
    saveHistory(url, data.title);
  } catch (err) {
    showError(err.message || "Something went wrong while fetching this link.");
  } finally {
    setLoading(false);
  }
});

renderHistory();
