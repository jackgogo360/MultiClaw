(() => {
  const STORAGE_KEY = "multiclaw_lang";

  function resolveInitialLang() {
    const params = new URLSearchParams(window.location.search);
    const paramLang = params.get("lang");
    if (paramLang === "zh" || paramLang === "en") {
      try {
        localStorage.setItem(STORAGE_KEY, paramLang);
      } catch {
        // Ignore storage errors in private browsing.
      }
      return paramLang;
    }
    try {
      const saved = localStorage.getItem(STORAGE_KEY);
      if (saved === "zh" || saved === "en") return saved;
    } catch {
      // Ignore storage errors.
    }
    return "zh";
  }

  function applyLang(lang) {
    document.documentElement.dataset.lang = lang;
    document.documentElement.lang = lang === "en" ? "en" : "zh-CN";

    const body = document.body;
    if (body) {
      const nextTitle = body.dataset[lang === "en" ? "titleEn" : "titleZh"];
      if (nextTitle) document.title = nextTitle;
      const metaDesc = document.querySelector('meta[name="description"]');
      const nextDesc = body.dataset[lang === "en" ? "descEn" : "descZh"];
      if (metaDesc && nextDesc) metaDesc.setAttribute("content", nextDesc);
    }

    document.querySelectorAll(".lang-btn[data-set-lang]").forEach((btn) => {
      const active = btn.getAttribute("data-set-lang") === lang;
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    });

    document.querySelectorAll("[data-placeholder-zh][data-placeholder-en]").forEach((el) => {
      el.setAttribute("placeholder", lang === "en" ? el.dataset.placeholderEn : el.dataset.placeholderZh);
    });

    document.querySelectorAll(".copy-btn").forEach((btn) => {
      if (btn.dataset.copied !== "true") {
        btn.textContent = lang === "en" ? "Copy" : "复制";
      }
    });
  }

  function setupLangButtons() {
    document.querySelectorAll(".lang-btn[data-set-lang]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const next = btn.getAttribute("data-set-lang");
        if (next !== "zh" && next !== "en") return;
        try {
          localStorage.setItem(STORAGE_KEY, next);
        } catch {
          // Ignore storage errors.
        }
        applyLang(next);
      });
    });
  }

  function setupMobileSidebar() {
    const toggle = document.getElementById("mobile-menu-btn");
    const sidebar = document.getElementById("docs-sidebar");
    if (!toggle || !sidebar) return;
    toggle.addEventListener("click", () => {
      const open = sidebar.classList.toggle("open");
      toggle.setAttribute("aria-expanded", open ? "true" : "false");
    });
  }

  function setupCopyButtons() {
    document.querySelectorAll("pre").forEach((pre) => {
      if (pre.parentElement && pre.parentElement.classList.contains("code-wrap")) return;
      const wrap = document.createElement("div");
      wrap.className = "code-wrap";
      pre.parentNode.insertBefore(wrap, pre);
      wrap.appendChild(pre);

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "copy-btn";
      btn.textContent = document.documentElement.dataset.lang === "en" ? "Copy" : "复制";
      btn.addEventListener("click", async () => {
        const text = pre.innerText || pre.textContent || "";
        try {
          await navigator.clipboard.writeText(text);
          btn.dataset.copied = "true";
          btn.textContent = document.documentElement.dataset.lang === "en" ? "Copied" : "已复制";
          setTimeout(() => {
            delete btn.dataset.copied;
            btn.textContent = document.documentElement.dataset.lang === "en" ? "Copy" : "复制";
          }, 1500);
        } catch {
          // Clipboard may be unavailable outside secure context.
        }
      });
      wrap.appendChild(btn);
    });
  }

  function setupLightbox() {
    const lightbox = document.getElementById("image-lightbox");
    const lightboxImg = document.getElementById("lightbox-image");
    const closeBtn = document.getElementById("lightbox-close");
    if (!lightbox || !lightboxImg || !closeBtn) return;

    document.querySelectorAll("img[data-zoomable]").forEach((img) => {
      img.addEventListener("click", () => {
        lightboxImg.setAttribute("src", img.getAttribute("src") || "");
        lightboxImg.setAttribute("alt", img.getAttribute("alt") || "");
        lightbox.hidden = false;
      });
    });

    const close = () => {
      lightbox.hidden = true;
      lightboxImg.setAttribute("src", "");
    };

    closeBtn.addEventListener("click", close);
    lightbox.addEventListener("click", (e) => {
      if (e.target === lightbox) close();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !lightbox.hidden) close();
    });
  }

  function setupApiFilter() {
    const search = document.getElementById("api-search-input");
    const pills = document.querySelectorAll(".filter-pill[data-group]");
    const rows = document.querySelectorAll("tr[data-api-group]");
    if (!search || !rows.length) return;

    let activeGroup = "all";

    const filterRows = () => {
      const q = search.value.trim().toLowerCase();
      rows.forEach((row) => {
        const group = row.getAttribute("data-api-group") || "";
        const text = (row.textContent || "").toLowerCase();
        const matchesGroup = activeGroup === "all" || group === activeGroup;
        const matchesQuery = !q || text.includes(q);
        row.hidden = !(matchesGroup && matchesQuery);
      });
    };

    search.addEventListener("input", filterRows);
    pills.forEach((pill) => {
      pill.addEventListener("click", () => {
        activeGroup = pill.getAttribute("data-group") || "all";
        pills.forEach((p) => p.classList.toggle("active", p === pill));
        filterRows();
      });
    });
  }

  const initialLang = resolveInitialLang();
  document.documentElement.dataset.lang = initialLang;

  document.addEventListener("DOMContentLoaded", () => {
    setupLangButtons();
    setupMobileSidebar();
    setupCopyButtons();
    setupLightbox();
    setupApiFilter();
    applyLang(initialLang);
  });
})();
