/* Progressive enhancement for Podcasts Connect UI. Strict CSP: no inline scripts. */
(function () {
  "use strict";

  function el(tag, attrs, text) {
    const node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        if (k === "class") node.className = attrs[k];
        else node.setAttribute(k, attrs[k]);
      });
    }
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function looksLikeUrl(raw) {
    return /^https?:\/\//i.test(raw) || raw.startsWith("@");
  }

  function buildPostForm(action, fields, label, cls) {
    const form = el("form", { method: "post", action: action, class: "inline-form" });
    Object.keys(fields).forEach(function (k) {
      form.appendChild(el("input", { type: "hidden", name: k, value: fields[k] }));
    });
    form.appendChild(el("button", { type: "submit", class: cls || "button btn-sm" }, label));
    return form;
  }

  function renderResults(container, items, mode, onClear) {
    container.innerHTML = "";
    const head = el("div", { class: "add-results-head" });
    const countLabel = items && items.length
      ? (mode === "preview" ? "Preview" : items.length + " result" + (items.length === 1 ? "" : "s"))
      : "No matching podcasts found.";
    head.appendChild(el("span", { class: "muted small" }, countLabel));
    const clearBtn = el("button", { type: "button", class: "button quiet btn-sm" }, "Clear");
    clearBtn.addEventListener("click", onClear);
    head.appendChild(clearBtn);
    container.appendChild(head);

    if (!items || !items.length) {
      container.hidden = false;
      return;
    }

    items.forEach(function (item) {
      const row = el("div", { class: "result-row" });
      if (item.artwork_url && /^https?:\/\//i.test(item.artwork_url)) {
        row.appendChild(
          el("img", {
            class: "result-art",
            src: item.artwork_url,
            alt: "",
            loading: "lazy",
            decoding: "async",
          })
        );
      }
      const meta = el("div", { class: "result-meta" });
      meta.appendChild(el("b", null, item.name || item.title || "Untitled"));
      const subBits = [];
      if (item.artist) subBits.push(item.artist);
      if (item.genre) subBits.push(item.genre);
      if (item.track_count) subBits.push(item.track_count + " episodes");
      if (item.kind) subBits.push(item.kind);
      if (item.language) subBits.push(item.language.toUpperCase());
      if (!subBits.length && item.rss_url) subBits.push(item.rss_url);
      if (subBits.length) meta.appendChild(el("small", null, subBits.join(" · ")));
      row.appendChild(meta);

      const actions = el("div", { class: "feed-actions" });
      if (item.in_library && item.following) {
        actions.appendChild(el("span", { class: "badge ok" }, "Following"));
      } else if (item.in_library && item.feed_id) {
        actions.appendChild(el("span", { class: "badge info" }, "In library"));
        actions.appendChild(
          buildPostForm("/podcasts/follow", { feed_id: item.feed_id }, "Follow", "button btn-sm")
        );
      } else {
        const targetUrl =
          item.rss_url || item.youtube || item.youtube_video || item.audio_url || item.url || "";
        if (targetUrl) {
          actions.appendChild(
            buildPostForm(
              "/podcasts/ingest",
              { url: targetUrl, name: item.name || "" },
              mode === "preview" ? "Add & Follow" : "Add & Follow",
              "button btn-sm"
            )
          );
        }
      }
      row.appendChild(actions);
      container.appendChild(row);
    });
    container.hidden = false;
  }

  /* 1. Unified Add / Lookup bar */
  const form = document.getElementById("unified-add-form");
  const input = document.getElementById("unified-add-input");
  const results = document.getElementById("unified-add-results");
  if (form && input && results) {
    const submitBtn = form.querySelector('button[type="submit"]');
    function clearResults() {
      results.innerHTML = "";
      results.hidden = true;
      input.focus();
    }
    form.addEventListener("submit", function (ev) {
      const val = (input.value || "").trim();
      if (!val) return;
      ev.preventDefault();
      if (submitBtn) submitBtn.disabled = true;
      results.innerHTML = "";
      results.appendChild(el("p", { class: "muted small" }, "Looking up…"));
      results.hidden = false;

      const endpoint = looksLikeUrl(val)
        ? "/podcasts/preview?url=" + encodeURIComponent(val)
        : "/podcasts/search?q=" + encodeURIComponent(val);
      const mode = looksLikeUrl(val) ? "preview" : "search";

      fetch(endpoint, { headers: { Accept: "application/json" } })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (data.error) {
            results.innerHTML = "";
            results.appendChild(el("p", { class: "notice-bar error" }, data.error));
            return;
          }
          if (mode === "preview") {
            data.url = val;
            renderResults(results, [data], "preview", clearResults);
          } else {
            renderResults(results, data.results || [], "search", clearResults);
          }
        })
        .catch(function (err) {
          results.innerHTML = "";
          results.appendChild(el("p", { class: "notice-bar error" }, String(err)));
        })
        .finally(function () {
          if (submitBtn) submitBtn.disabled = false;
        });
    });
  }

  /* 2. In-place Follow / Unfollow (preserves tab and scroll position) */
  document.addEventListener("submit", function (ev) {
    const f = ev.target;
    if (!(f instanceof HTMLFormElement) || !f.hasAttribute("data-follow-form")) return;
    ev.preventDefault();
    const btn = f.querySelector('button[type="submit"]');
    if (btn) btn.disabled = true;
    const body = new URLSearchParams(new FormData(f));
    fetch(f.action, {
      method: "POST",
      headers: { Accept: "application/json" },
      body: body,
    })
      .then(function (r) {
        if (!r.ok) throw new Error("Request failed (" + r.status + ")");
        return r.json();
      })
      .then(function (data) {
        if (!data || !data.ok) throw new Error("Unexpected response");
        const nowFollowing = Boolean(data.following);
        f.action = nowFollowing ? "/podcasts/unfollow" : "/podcasts/follow";
        if (btn) {
          btn.textContent = nowFollowing ? "Unfollow" : "Follow";
          btn.className = nowFollowing ? "button secondary btn-sm" : "button btn-sm";
        }
        const card = f.closest(".feed-card");
        if (card) card.setAttribute("data-following", nowFollowing ? "1" : "0");
        const tabCount = document.querySelector('.app-nav a[href="/?tab=following"] .tab-count');
        if (tabCount) {
          const cur = parseInt(tabCount.textContent || "0", 10);
          if (!Number.isNaN(cur)) {
            tabCount.textContent = String(Math.max(0, cur + (nowFollowing ? 1 : -1)));
          }
        }
      })
      .catch(function () {
        f.removeAttribute("data-follow-form");
        f.submit();
      })
      .finally(function () {
        if (btn) btn.disabled = false;
      });
  });

  /* 3. Instant filter, sort, and feed-error chip on Following / All library */
  const filterInput = document.getElementById("library-filter");
  const sortSelect = document.getElementById("library-sort");
  const errorChip = document.getElementById("error-filter-chip");
  const feedList = document.getElementById("main-feed-list");
  if (feedList && (filterInput || sortSelect || errorChip)) {
    const cards = Array.prototype.slice.call(feedList.querySelectorAll(".feed-card"));
    cards.forEach(function (c, idx) { c.setAttribute("data-idx", String(idx)); });
    let onlyErrors = false;

    function applyFilterSort() {
      const q = filterInput ? (filterInput.value || "").trim().toLowerCase() : "";
      const mode = sortSelect ? sortSelect.value : "default";
      const sorted = cards.slice().sort(function (a, b) {
        if (mode === "az") {
          return (a.getAttribute("data-name") || "").localeCompare(b.getAttribute("data-name") || "");
        }
        if (mode === "recent") {
          return (b.getAttribute("data-latest") || "").localeCompare(a.getAttribute("data-latest") || "");
        }
        if (mode === "errors") {
          const ea = a.getAttribute("data-error") === "1" ? 0 : 1;
          const eb = b.getAttribute("data-error") === "1" ? 0 : 1;
          if (ea !== eb) return ea - eb;
        }
        return Number(a.getAttribute("data-idx") || 0) - Number(b.getAttribute("data-idx") || 0);
      });
      sorted.forEach(function (card) {
        const name = card.getAttribute("data-name") || "";
        const hasErr = card.getAttribute("data-error") === "1";
        const matchQ = !q || name.indexOf(q) !== -1;
        const matchE = !onlyErrors || hasErr;
        card.hidden = !(matchQ && matchE);
        feedList.appendChild(card);
      });
    }

    if (filterInput) filterInput.addEventListener("input", applyFilterSort);
    if (sortSelect) sortSelect.addEventListener("change", applyFilterSort);
    if (errorChip) {
      errorChip.addEventListener("click", function () {
        onlyErrors = !onlyErrors;
        errorChip.setAttribute("aria-pressed", onlyErrors ? "true" : "false");
        applyFilterSort();
      });
    }
  }

  /* 4. Close open card overflow menus on outside click or Escape */
  document.addEventListener("click", function (ev) {
    document.querySelectorAll("details.card-menu[open]").forEach(function (menu) {
      if (!menu.contains(ev.target)) menu.open = false;
    });
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape") {
      document.querySelectorAll("details.card-menu[open]").forEach(function (menu) {
        menu.open = false;
      });
    }
  });

  /* 5. Copy transcript button on Episode Reader */
  document.addEventListener("click", function (ev) {
    const btn = ev.target instanceof Element ? ev.target.closest("[data-copy-target]") : null;
    if (!btn) return;
    const targetId = btn.getAttribute("data-copy-target");
    const box = targetId ? document.getElementById(targetId) : null;
    if (!box || !navigator.clipboard) return;
    navigator.clipboard.writeText(box.textContent || "").then(function () {
      const orig = btn.textContent;
      btn.textContent = "Copied";
      window.setTimeout(function () { btn.textContent = orig; }, 1800);
    });
  });
})();
