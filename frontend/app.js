(() => {
  "use strict";

  const TAB_ORDER = ["overview", "cards", "transactions", "accounts", "analytics", "planning"];
  const TAB_TITLES = {
    overview: "Visão Geral",
    cards: "Cartões & Faturas",
    transactions: "Extrato",
    accounts: "Cofrinhos & Contas",
    analytics: "Analytics",
    planning: "Planejamento & Regras",
  };

  const CATEGORY_PALETTE = [
    "#10b981",
    "#38bdf8",
    "#f59e0b",
    "#a78bfa",
    "#f06565",
    "#14b8a6",
    "#fb7185",
    "#60a5fa",
    "#facc15",
    "#94a3b8",
  ];

  const TILT_ENABLED =
    typeof window.matchMedia === "function" &&
    window.matchMedia("(hover: hover) and (pointer: fine)").matches &&
    !window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  const PRIVACY_KEY = "zt_privacy_mode";

  const state = {
    activeTab: "overview",
    selectedMonth: null,
    availableMonths: [],
    projectionMonths: 12,
    selectedCardId: "all",
    cardsData: null,
    accountsCache: null,
    categoriesCache: [],
    includeZeroInv: false,
    analyticsMonths: 6,
    privacyMode: localStorage.getItem(PRIVACY_KEY) === "1",
    txFilters: {
      search: "",
      month: "",
      account_id: "",
      category: "",
      tx_type: "",
      hideTransfers: true,
      uncategorizedOnly: false,
      page: 1,
      pageSize: 30,
    },
    charts: {},
  };

  // ------------------------------------------------------------------
  // Privacy Mode
  // ------------------------------------------------------------------

  function applyPrivacyMode() {
    document.body.classList.toggle("privacy-mode", state.privacyMode);
    const btn = document.getElementById("privacyToggleBtn");
    if (btn) btn.setAttribute("aria-pressed", state.privacyMode ? "true" : "false");
  }

  function togglePrivacyMode() {
    state.privacyMode = !state.privacyMode;
    localStorage.setItem(PRIVACY_KEY, state.privacyMode ? "1" : "0");
    applyPrivacyMode();
    toast(state.privacyMode ? "Modo privacidade ativado." : "Modo privacidade desativado.");
  }

  document.getElementById("privacyToggleBtn").addEventListener("click", togglePrivacyMode);
  applyPrivacyMode();

  // ------------------------------------------------------------------
  // 3D Tilt Controller (Desktop fine pointer + rAF throttled)
  // ------------------------------------------------------------------

  function bindTiltCards(root = document) {
    if (!TILT_ENABLED) return;
    root.querySelectorAll(".kpi-card, .credit-card-tile").forEach((card) => {
      if (card.dataset.tiltBound === "1") return;
      card.dataset.tiltBound = "1";
      card.classList.add("tilt-card");

      let rafId = null;
      let lastEvent = null;
      const maxDeg = 3.5;

      card.addEventListener("mousemove", (e) => {
        lastEvent = e;
        if (rafId !== null) return;
        rafId = window.requestAnimationFrame(() => {
          rafId = null;
          if (!lastEvent) return;
          const rect = card.getBoundingClientRect();
          if (!rect.width || !rect.height) return;
          const px = (lastEvent.clientX - rect.left) / rect.width;
          const py = (lastEvent.clientY - rect.top) / rect.height;
          const rotY = (px - 0.5) * 2 * maxDeg;
          const rotX = (0.5 - py) * 2 * maxDeg;
          card.style.setProperty("--mx", `${(px * 100).toFixed(1)}%`);
          card.style.setProperty("--my", `${(py * 100).toFixed(1)}%`);
          card.style.transform = `perspective(900px) rotateX(${rotX.toFixed(2)}deg) rotateY(${rotY.toFixed(2)}deg)`;
        });
      });

      card.addEventListener("mouseleave", () => {
        if (rafId !== null) {
          window.cancelAnimationFrame(rafId);
          rafId = null;
        }
        lastEvent = null;
        card.style.transform = "";
      });
    });
  }

  // ------------------------------------------------------------------
  // Formatting & Helpers
  // ------------------------------------------------------------------

  function esc(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function fmtMoney(value, currency = "BRL") {
    const num = Number(value || 0);
    const curr = (currency || "BRL").toUpperCase();
    try {
      return new Intl.NumberFormat("pt-BR", {
        style: "currency",
        currency: curr,
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      }).format(num);
    } catch {
      return `${curr} ${num.toFixed(2)}`;
    }
  }

  function moneySpan(value, currency = "BRL", cls = "") {
    return `<span class="money tabular ${cls}">${fmtMoney(value, currency)}</span>`;
  }

  function fmtMonth(ym) {
    if (!ym || !/^\d{4}-\d{2}$/.test(ym)) return ym || "—";
    const [y, m] = ym.split("-");
    const names = ["Jan", "Fev", "Mar", "Abr", "Mai", "Jun", "Jul", "Ago", "Set", "Out", "Nov", "Dez"];
    return `${names[Number(m) - 1]} ${y}`;
  }

  function fmtShortDate(iso) {
    if (!iso) return "—";
    const s = String(iso).slice(0, 10);
    if (/^\d{4}-\d{2}-\d{2}$/.test(s)) {
      const [y, m, d] = s.split("-");
      return `${d}/${m}/${y.slice(2)}`;
    }
    return s;
  }

  function todayLocalIso() {
    const d = new Date();
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    return `${y}-${m}-${day}`;
  }

  function fmtDateTime(iso) {
    if (!iso) return "Nunca";
    try {
      return new Intl.DateTimeFormat("pt-BR", {
        day: "2-digit",
        month: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
      }).format(new Date(iso));
    } catch {
      return String(iso).slice(0, 16);
    }
  }

  function escapeRegex(str) {
    return String(str).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }

  function buildRegexFromDescription(desc) {
    let cleaned = String(desc || "").trim();
    cleaned = cleaned.replace(
      /^(pix\s+(?:enviado|recebido)(?:\s+devolvido)?\s*[-–:]?\s*|compra\s+(?:no\s+)?(?:d[ée]bito|cr[ée]dito)\s*[-–:]?\s*|pag\*\s*|mp\*\s*)/i,
      ""
    );
    cleaned = cleaned.replace(/\s*(?:parc(?:ela)?\s*\d+\s*\/\s*\d+|\d{1,2}\s*\/\s*\d{1,2})\s*$/i, "");
    cleaned = cleaned.replace(/\s+/g, " ").trim();
    // Keep up to 3 significant leading words to avoid over-fitting random IDs.
    const tokens = cleaned.split(" ").filter((t) => t && !/^\d{3,}$/.test(t));
    const core = (tokens.length ? tokens.slice(0, 3).join(" ") : cleaned).trim();
    if (!core) return "";
    return `\\b${escapeRegex(core)}\\b`;
  }

  function toast(message, type = "ok") {
    const container = document.getElementById("toastContainer");
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = message;
    container.appendChild(el);
    setTimeout(() => el.remove(), 3800);
  }

  async function api(path, options = {}) {
    const opts = {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    };
    const res = await fetch(path, opts);
    let data = null;
    try {
      data = await res.json();
    } catch {
      data = null;
    }
    if (!res.ok) {
      const detail = data?.detail || `HTTP ${res.status}`;
      throw new Error(detail);
    }
    return data;
  }

  // ------------------------------------------------------------------
  // ECharts Helper
  // ------------------------------------------------------------------

  function ensureChart(key, elId) {
    const el = document.getElementById(elId);
    if (!el || typeof window.echarts === "undefined") return null;
    if (!state.charts[key] || state.charts[key].isDisposed()) {
      state.charts[key] = window.echarts.init(el, null, { renderer: "canvas" });
    }
    return state.charts[key];
  }

  function resizeAllCharts() {
    Object.values(state.charts).forEach((chart) => {
      if (chart && !chart.isDisposed()) chart.resize();
    });
  }

  window.addEventListener("resize", () => {
    clearTimeout(window.__ztResizeTimer);
    window.__ztResizeTimer = setTimeout(resizeAllCharts, 120);
  });

  // ------------------------------------------------------------------
  // Modal Manager
  // ------------------------------------------------------------------

  function isModalOpen() {
    return !document.getElementById("modalBackdrop").hidden;
  }

  function openModal(title, html, onReady) {
    const backdrop = document.getElementById("modalBackdrop");
    document.getElementById("modalTitle").textContent = title;
    const body = document.getElementById("modalBody");
    body.innerHTML = html;
    backdrop.hidden = false;
    if (onReady) onReady(body);
  }

  function closeModal() {
    document.getElementById("modalBackdrop").hidden = true;
    document.getElementById("modalBody").innerHTML = "";
  }

  document.getElementById("modalCloseBtn").addEventListener("click", closeModal);
  document.getElementById("modalBackdrop").addEventListener("click", (e) => {
    if (e.target.id === "modalBackdrop") closeModal();
  });

  // ------------------------------------------------------------------
  // Navigation & Keyboard Shortcuts
  // ------------------------------------------------------------------

  function goToUncategorized() {
    state.txFilters.uncategorizedOnly = true;
    state.txFilters.category = "";
    state.txFilters.page = 1;
    switchTab("transactions");
  }

  function switchTab(tab) {
    if (!TAB_TITLES[tab]) return;
    state.activeTab = tab;
    document.getElementById("pageTitle").textContent = TAB_TITLES[tab];

    document.querySelectorAll("[data-tab]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tab);
    });
    document.querySelectorAll("[data-tab-panel]").forEach((panel) => {
      panel.classList.toggle("active", panel.dataset.tabPanel === tab);
    });

    refreshActiveTab().then(() => {
      setTimeout(resizeAllCharts, 60);
    });
  }

  document.getElementById("sidebarNav").addEventListener("click", (e) => {
    if (e.target.closest("#navUncatBadge")) {
      e.stopPropagation();
      goToUncategorized();
      return;
    }
    const btn = e.target.closest("[data-tab]");
    if (btn) switchTab(btn.dataset.tab);
  });
  document.getElementById("bottomNav").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-tab]");
    if (btn) switchTab(btn.dataset.tab);
  });

  document.getElementById("sidebarToggleBtn").addEventListener("click", () => {
    document.getElementById("appShell").classList.toggle("sidebar-collapsed");
    setTimeout(resizeAllCharts, 230);
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && isModalOpen()) {
      closeModal();
      return;
    }
    if (e.ctrlKey || e.metaKey || e.altKey || isModalOpen()) return;
    const tag = (e.target?.tagName || "").toUpperCase();
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || e.target?.isContentEditable) {
      return;
    }

    if (e.key === "p" || e.key === "P") {
      e.preventDefault();
      togglePrivacyMode();
    } else if (e.key === "/") {
      e.preventDefault();
      if (state.activeTab !== "transactions") {
        switchTab("transactions");
      }
      setTimeout(() => {
        const inp = document.getElementById("txSearchInput");
        if (inp) inp.focus();
      }, 120);
    } else if (/^[1-6]$/.test(e.key)) {
      const idx = Number(e.key) - 1;
      if (TAB_ORDER[idx]) switchTab(TAB_ORDER[idx]);
    }
  });

  function populateMonthSelects(months, selected) {
    state.availableMonths = months;
    const globalSel = document.getElementById("globalMonthSelect");
    globalSel.innerHTML = months
      .map((ym) => `<option value="${esc(ym)}" ${ym === selected ? "selected" : ""}>${esc(fmtMonth(ym))}</option>`)
      .join("");

    const txSel = document.getElementById("txMonthFilter");
    const prevVal = state.txFilters.month;
    txSel.innerHTML =
      `<option value="">Todos os meses</option>` +
      months
        .map((ym) => `<option value="${esc(ym)}" ${ym === prevVal ? "selected" : ""}>${esc(fmtMonth(ym))}</option>`)
        .join("");
  }

  document.getElementById("globalMonthSelect").addEventListener("change", (e) => {
    state.selectedMonth = e.target.value;
    refreshActiveTab();
  });

  function updateSyncHeader(lastSync, expiry, fxRates) {
    const dot = document.getElementById("syncStatusDot");
    const txt = document.getElementById("syncStatusText");
    if (lastSync) {
      dot.className = `status-dot ${lastSync.status || ""}`;
      txt.textContent = `Sync ${fmtDateTime(lastSync.finished_at || lastSync.started_at)}`;
    } else {
      dot.className = "status-dot";
      txt.textContent = "Sem sync";
    }

    const fxEl = document.getElementById("sidebarFxValues");
    const pairs = Object.entries(fxRates || {});
    if (pairs.length) {
      fxEl.innerHTML = pairs
        .sort()
        .map(([k, v]) => `<span>${esc(k)}: ${Number(v).toFixed(4)}</span>`)
        .join("");
    } else {
      fxEl.textContent = "—";
    }

    const alertEl = document.getElementById("expiryAlert");
    if (expiry && (expiry.status === "warning" || expiry.status === "expired")) {
      alertEl.hidden = false;
      alertEl.classList.toggle("expired", expiry.status === "expired");
      if (expiry.status === "expired") {
        alertEl.textContent = `Atenção: a chave Pluggy expirou em ${fmtShortDate(expiry.expires_at)}. Renove PLUGGY_KEY_EXPIRES_AT e credenciais no .env.`;
      } else {
        alertEl.textContent = `Aviso: a chave Pluggy expira em ${expiry.days_remaining} dia(s) (${fmtShortDate(expiry.expires_at)}).`;
      }
    } else {
      alertEl.hidden = true;
    }
  }

  function updateUncatBadge(count) {
    const badge = document.getElementById("navUncatBadge");
    const chipCount = document.getElementById("chipUncatCount");
    chipCount.textContent = String(count || 0);
    if (count > 0) {
      badge.hidden = false;
      badge.textContent = String(count);
      badge.title = `${count} transação(ões) sem categoria — clicar para filtrar`;
    } else {
      badge.hidden = true;
    }
  }

  // ------------------------------------------------------------------
  // Sync Trigger
  // ------------------------------------------------------------------

  document.getElementById("syncNowBtn").addEventListener("click", async () => {
    const btn = document.getElementById("syncNowBtn");
    const icon = btn.querySelector(".sync-icon");
    btn.disabled = true;
    icon.classList.add("spinning");
    try {
      const res = await api("/api/sync", { method: "POST", body: JSON.stringify({ only: "all" }) });
      const totalNew = (res.results || []).reduce((s, r) => s + (r.transactions_new || 0), 0);
      toast(
        `Sync concluído (${res.status}). ${totalNew} nova(s) transação(ões), ${res.transfer_pairs_detected} par(es) interno(s).`,
        res.status === "ok" ? "ok" : "warning"
      );
      await refreshActiveTab();
    } catch (err) {
      toast(`Falha na sincronização: ${err.message}`, "error");
    } finally {
      btn.disabled = false;
      icon.classList.remove("spinning");
    }
  });

  // ------------------------------------------------------------------
  // TAB 1: Overview
  // ------------------------------------------------------------------

  async function loadOverview() {
    const q = state.selectedMonth ? `?month=${encodeURIComponent(state.selectedMonth)}` : "";
    const data = await api(`/api/overview${q}`);
    state.selectedMonth = data.selected_month;
    populateMonthSelects(data.available_months, data.selected_month);
    updateSyncHeader(data.last_sync, data.pluggy_key_expiry, data.fx_rates);
    updateUncatBadge(data.uncategorized_count);

    const t = data.totals;
    document.getElementById("kpiNetWorth").textContent = fmtMoney(t.patrimonio_liquido_brl);
    document.getElementById("kpiGrossAssets").textContent = `Ativos brutos: ${fmtMoney(t.ativos_brutos_brl)}`;
    document.getElementById("kpiLiquid").textContent = fmtMoney(t.saldo_livre_brl);
    document.getElementById("kpiWiseSub").textContent = `Wise (BRL): ${fmtMoney(t.wise_brl)}`;
    document.getElementById("kpiInvestments").textContent = fmtMoney(t.cofrinhos_brl);
    document.getElementById("kpiInvoices").textContent = fmtMoney(t.faturas_abertas_brl);

    const cf = data.cashflow;
    const netEl = document.getElementById("kpiMonthNet");
    netEl.textContent = fmtMoney(cf.net);
    netEl.className = `kpi-value tabular money ${cf.net >= 0 ? "text-positive" : "text-negative"}`;
    const expDelta =
      cf.expenses_delta_pct !== null
        ? ` · ${cf.expenses_delta_pct > 0 ? "+" : ""}${cf.expenses_delta_pct}% vs ${fmtMonth(cf.prev_month)}`
        : "";
    document.getElementById("kpiCashflowMeta").innerHTML =
      `<span class="money" style="white-space:nowrap">+${fmtMoney(cf.income)}</span> / ` +
      `<span class="money" style="white-space:nowrap">−${fmtMoney(cf.expenses)}</span>${esc(expDelta)}`;

    const srPill = document.getElementById("savingsRatePill");
    srPill.textContent = `Poupança ${cf.savings_rate}%`;
    srPill.className = `pill ${cf.savings_rate >= 15 ? "pill-positive" : cf.savings_rate >= 0 ? "pill-cyan" : "pill-negative"}`;

    document.getElementById("overviewCatSubtitle").textContent = fmtMonth(data.selected_month);
    const goUncat = document.getElementById("overviewGoUncatBtn");
    if (data.uncategorized_count > 0) {
      goUncat.hidden = false;
      goUncat.textContent = `${data.uncategorized_count} sem categoria`;
      goUncat.onclick = goToUncategorized;
    } else {
      goUncat.hidden = true;
    }

    const tbody = document.getElementById("overviewInstitutionsBody");
    if (!data.institutions.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="empty-state">Nenhuma instituição sincronizada ainda.</td></tr>`;
    } else {
      tbody.innerHTML = data.institutions
        .map(
          (i) => `
          <tr>
            <td><strong>${esc(i.institution_name)}</strong><div class="tx-sub">${i.accounts_count} conta(s) · ${i.active_investments_count} cofrinho(s)</div></td>
            <td class="num">${moneySpan(i.liquid_brl)}</td>
            <td class="num">${moneySpan(i.investments_brl, "BRL", "text-cyan")}</td>
            <td class="num">${moneySpan(i.credit_open_brl, "BRL", i.credit_open_brl > 0 ? "text-negative" : "muted")}</td>
            <td class="num"><strong>${moneySpan(i.net_brl, "BRL", i.net_brl >= 0 ? "text-positive" : "text-negative")}</strong></td>
          </tr>`
        )
        .join("");
    }

    // Cashflow chart
    const cfChart = ensureChart("overviewCashflow", "chartOverviewCashflow");
    if (cfChart) {
      cfChart.setOption({
        backgroundColor: "transparent",
        tooltip: {
          trigger: "axis",
          backgroundColor: "rgba(15,20,32,0.92)",
          borderColor: "rgba(255,255,255,0.12)",
          textStyle: { color: "#eef2f8", fontSize: 12 },
          valueFormatter: (v) => fmtMoney(v),
        },
        legend: {
          bottom: 0,
          textStyle: { color: "#a2aec6", fontSize: 12 },
          itemWidth: 10,
          itemHeight: 10,
        },
        grid: { left: 10, right: 12, top: 14, bottom: 38, containLabel: true },
        xAxis: {
          type: "category",
          data: data.recent_cashflow.map((m) => fmtMonth(m.month)),
          axisLine: { lineStyle: { color: "rgba(255,255,255,0.08)" } },
          axisLabel: { color: "#a2aec6", fontSize: 11 },
        },
        yAxis: {
          type: "value",
          splitLine: { lineStyle: { color: "rgba(255,255,255,0.05)" } },
          axisLabel: { color: "#6e7b96", fontSize: 11, formatter: (v) => (v >= 1000 ? `${(v / 1000).toFixed(1)}k` : v) },
        },
        series: [
          {
            name: "Entradas",
            type: "bar",
            barMaxWidth: 22,
            itemStyle: { color: "#10b981", borderRadius: [5, 5, 0, 0] },
            data: data.recent_cashflow.map((m) => m.income),
          },
          {
            name: "Saídas",
            type: "bar",
            barMaxWidth: 22,
            itemStyle: { color: "#f06565", borderRadius: [5, 5, 0, 0] },
            data: data.recent_cashflow.map((m) => m.expenses),
          },
        ],
      });
    }

    // Categories donut chart
    const catChart = ensureChart("overviewCategories", "chartOverviewCategories");
    if (catChart) {
      const cats = data.top_categories.slice(0, 8);
      if (!cats.length) {
        catChart.clear();
        catChart.setOption({
          title: {
            text: "Sem gastos reais no mês",
            left: "center",
            top: "center",
            textStyle: { color: "#6e7b96", fontSize: 13, fontWeight: "normal" },
          },
        });
      } else {
        catChart.clear();
        catChart.setOption({
          backgroundColor: "transparent",
          color: CATEGORY_PALETTE,
          tooltip: {
            trigger: "item",
            backgroundColor: "rgba(15,20,32,0.92)",
            borderColor: "rgba(255,255,255,0.12)",
            textStyle: { color: "#eef2f8", fontSize: 12 },
            formatter: (p) => `${esc(p.name)}<br/><strong>${fmtMoney(p.value)}</strong> (${p.percent}%)`,
          },
          legend: {
            orient: "vertical",
            right: 4,
            top: "center",
            textStyle: { color: "#a2aec6", fontSize: 11.5 },
            itemWidth: 9,
            itemHeight: 9,
          },
          series: [
            {
              type: "pie",
              radius: ["52%", "78%"],
              center: ["36%", "50%"],
              label: { show: false },
              itemStyle: { borderColor: "#0c101a", borderWidth: 2 },
              data: cats.map((c) => ({ name: c.category, value: c.amount })),
            },
          ],
        });
      }
    }

    bindTiltCards(document.getElementById("tab-overview"));
  }

  // ------------------------------------------------------------------
  // TAB 2: Credit Cards & Installments
  // ------------------------------------------------------------------

  function openCardCycleModal(card) {
    const rawInfo = [];
    if (card.raw_close_date) rawInfo.push(`Fech. banco: ${fmtShortDate(card.raw_close_date)}`);
    if (card.raw_due_date) rawInfo.push(`Venc. banco: ${fmtShortDate(card.raw_due_date)}`);
    const rawLine = rawInfo.length ? rawInfo.join(" · ") : "Banco não informou datas de ciclo.";

    openModal(
      `Ciclo — ${card.institution_name} ${card.name}`,
      `
      <form id="cardCycleForm" class="form-grid">
        <div class="form-field">
          <label>Dia de fechamento (1–31)</label>
          <input type="number" name="close_day" min="1" max="31" value="${card.custom_close_day ?? ""}" placeholder="Automático">
        </div>
        <div class="form-field">
          <label>Dia de vencimento (1–31)</label>
          <input type="number" name="due_day" min="1" max="31" value="${card.custom_due_day ?? ""}" placeholder="Automático">
        </div>
        <div class="form-field full">
          <div class="muted">${esc(rawLine)}</div>
          <div class="muted">Se ficar em branco, datas passadas em faturas abertas são projetadas automaticamente.</div>
        </div>
        <div class="form-actions split full">
          <button type="button" class="btn btn-secondary btn-sm" id="cardCycleAutoBtn">Usar automático</button>
          <div style="display:flex;gap:8px;">
            <button type="button" class="btn btn-secondary" id="cancelCardCycle">Cancelar</button>
            <button type="submit" class="btn btn-primary">Salvar</button>
          </div>
        </div>
      </form>`,
      (body) => {
        body.querySelector("#cancelCardCycle").addEventListener("click", closeModal);
        body.querySelector("#cardCycleAutoBtn").addEventListener("click", async () => {
          try {
            await api(`/api/cards/${card.id}/dates`, {
              method: "PATCH",
              body: JSON.stringify({ close_day: null, due_day: null }),
            });
            toast("Ciclo revertido para modo automático.");
            closeModal();
            loadCards();
          } catch (err) {
            toast(`Erro: ${err.message}`, "error");
          }
        });
        body.querySelector("#cardCycleForm").addEventListener("submit", async (e) => {
          e.preventDefault();
          const fd = new FormData(e.target);
          const rawClose = String(fd.get("close_day") || "").trim();
          const rawDue = String(fd.get("due_day") || "").trim();
          try {
            await api(`/api/cards/${card.id}/dates`, {
              method: "PATCH",
              body: JSON.stringify({
                close_day: rawClose ? Number(rawClose) : null,
                due_day: rawDue ? Number(rawDue) : null,
              }),
            });
            toast("Ciclo do cartão atualizado.");
            closeModal();
            loadCards();
          } catch (err) {
            toast(`Erro: ${err.message}`, "error");
          }
        });
      }
    );
  }

  async function loadCards() {
    const data = await api(`/api/cards?projection_months=${state.projectionMonths}`);
    state.cardsData = data;

    const grid = document.getElementById("creditCardsGrid");
    if (!data.cards.length) {
      grid.innerHTML = `<div class="card empty-state">Nenhum cartão de crédito encontrado.</div>`;
    } else {
      grid.innerHTML = data.cards
        .map((c) => {
          const pct = Math.min(100, c.utilization_pct || 0);
          const barClass = pct >= 85 ? "danger" : pct >= 60 ? "warning" : "";
          const selected = String(state.selectedCardId) === String(c.id);
          const effClose = c.effective_close_date || c.balance_close_date;
          const effDue = c.effective_due_date || c.balance_due_date;
          const closeBadge =
            c.custom_close_day !== null && c.custom_close_day !== undefined
              ? `<span class="micro-badge micro-cyan">Manual</span>`
              : "";
          const dueBadge = c.due_date_estimated
            ? `<span class="micro-badge micro-amber" title="Data projetada (banco retornou ${esc(fmtShortDate(c.raw_due_date))})">Estimado</span>`
            : c.custom_due_day !== null && c.custom_due_day !== undefined
              ? `<span class="micro-badge micro-cyan">Manual</span>`
              : "";
          return `
            <article class="credit-card-tile ${selected ? "selected" : ""}" data-card-id="${c.id}">
              <div class="cc-top">
                <div>
                  <div class="cc-inst">${esc(c.institution_name)}</div>
                  <div class="cc-name">${esc(c.name)}</div>
                </div>
                <span class="pill ${pct >= 80 ? "pill-negative" : "pill-cyan"} tabular">${c.utilization_pct}% usado</span>
              </div>
              <div class="cc-balance tabular money">${fmtMoney(c.balance_brl)}</div>
              <div class="progress-track"><div class="progress-fill ${barClass}" style="width:${pct}%"></div></div>
              <div class="cc-meta tabular">
                <span>Limite: <span class="money">${c.credit_limit !== null ? fmtMoney(c.credit_limit) : "—"}</span></span>
                <span>Disp.: <span class="money">${c.available_credit_limit !== null ? fmtMoney(c.available_credit_limit) : "—"}</span></span>
              </div>
              <div class="cc-meta">
                <span class="cc-date-group">Fech.: ${effClose ? fmtShortDate(effClose) : "—"} ${closeBadge}</span>
                <span class="cc-date-group">Venc.: ${effDue ? fmtShortDate(effDue) : "—"} ${dueBadge}</span>
              </div>
              <div class="cc-footer">
                <button type="button" class="cc-config-btn" data-config-card="${c.id}" title="Configurar dias de fechamento e vencimento">
                  <svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg>
                  <span>Configurar ciclo</span>
                </button>
              </div>
            </article>`;
        })
        .join("");

      grid.querySelectorAll("[data-config-card]").forEach((btn) => {
        btn.addEventListener("click", (e) => {
          e.stopPropagation();
          const cardId = btn.dataset.configCard;
          const card = data.cards.find((item) => String(item.id) === String(cardId));
          if (card) openCardCycleModal(card);
        });
      });

      grid.querySelectorAll("[data-card-id]").forEach((el) => {
        el.addEventListener("click", () => {
          const id = el.dataset.cardId;
          state.selectedCardId = state.selectedCardId === id ? "all" : id;
          document.getElementById("cardTxFilterSelect").value = state.selectedCardId;
          renderCardTransactions();
          grid.querySelectorAll("[data-card-id]").forEach((tile) => {
            tile.classList.toggle("selected", tile.dataset.cardId === String(state.selectedCardId));
          });
        });
      });

      bindTiltCards(grid);
    }

    const filterSel = document.getElementById("cardTxFilterSelect");
    filterSel.innerHTML =
      `<option value="all">Todos os cartões</option>` +
      data.cards
        .map((c) => `<option value="${c.id}" ${String(state.selectedCardId) === String(c.id) ? "selected" : ""}>${esc(c.institution_name)} — ${esc(c.name)}</option>`)
        .join("");

    const projChart = ensureChart("cardProjection", "chartCardProjection");
    if (projChart) {
      projChart.setOption({
        backgroundColor: "transparent",
        tooltip: {
          trigger: "axis",
          backgroundColor: "rgba(15,20,32,0.92)",
          borderColor: "rgba(255,255,255,0.12)",
          textStyle: { color: "#eef2f8", fontSize: 12 },
          valueFormatter: (v) => fmtMoney(v),
        },
        grid: { left: 10, right: 12, top: 18, bottom: 26, containLabel: true },
        xAxis: {
          type: "category",
          data: data.projection.map((p) => fmtMonth(p.month)),
          axisLine: { lineStyle: { color: "rgba(255,255,255,0.08)" } },
          axisLabel: { color: "#a2aec6", fontSize: 11 },
        },
        yAxis: {
          type: "value",
          splitLine: { lineStyle: { color: "rgba(255,255,255,0.05)" } },
          axisLabel: { color: "#6e7b96", fontSize: 11 },
        },
        series: [
          {
            name: "Parcelas projetadas",
            type: "bar",
            barMaxWidth: 28,
            itemStyle: { color: "#38bdf8", borderRadius: [5, 5, 0, 0] },
            data: data.projection.map((p) => p.total),
          },
        ],
      });
    }

    document.getElementById("activeInstTotalSubtitle").innerHTML =
      `Total restante: ${moneySpan(data.totals.active_installments_remaining_brl)}`;
    const instBody = document.getElementById("activeInstallmentsBody");
    if (!data.active_installments.length) {
      instBody.innerHTML = `<tr><td colspan="4" class="empty-state">Nenhum parcelamento em aberto no momento.</td></tr>`;
    } else {
      instBody.innerHTML = data.active_installments
        .map(
          (i) => `
          <tr>
            <td>
              <div class="tx-desc">${esc(i.description)}</div>
              <div class="tx-sub">${esc(i.card_label)}</div>
            </td>
            <td class="num">${i.current_installment}/${i.total_installments}</td>
            <td class="num">${moneySpan(i.installment_amount)}</td>
            <td class="num">${moneySpan(i.remaining_total, "BRL", "text-amber")}</td>
          </tr>`
        )
        .join("");
    }

    renderCardTransactions();
  }

  function renderCardTransactions() {
    const data = state.cardsData;
    const body = document.getElementById("cardTransactionsBody");
    if (!data) return;

    const selected = state.selectedCardId;
    let txs = [];
    if (selected === "all") {
      data.cards.forEach((c) => txs.push(...c.transactions));
      txs.sort((a, b) => (b.date > a.date ? 1 : b.date < a.date ? -1 : b.id - a.id));
    } else {
      const card = data.cards.find((c) => String(c.id) === String(selected));
      if (card) txs = card.transactions;
    }

    document.getElementById("cardTxSubtitle").textContent = `${txs.length} lançamento(s) exibido(s)`;
    if (!txs.length) {
      body.innerHTML = `<tr><td colspan="5" class="empty-state">Sem lançamentos para o cartão selecionado.</td></tr>`;
      return;
    }
    body.innerHTML = txs
      .slice(0, 120)
      .map(
        (t) => `
        <tr>
          <td class="tabular muted">${fmtShortDate(t.date)}</td>
          <td><div class="tx-desc">${esc(t.description || "—")}</div><div class="tx-sub">${esc(t.institution_name)} · ${esc(t.account_name)}${t.is_internal_transfer ? ' · <span class="pill pill-cyan">Interna</span>' : ""}</div></td>
          <td>${t.category ? `<span class="pill">${esc(t.category)}</span>` : `<span class="pill pill-amber">Sem categoria</span>`}</td>
          <td class="num muted">${t.installment_number && t.total_installments ? `${t.installment_number}/${t.total_installments}` : "—"}</td>
          <td class="num">${moneySpan(t.amount, t.currency_code, t.amount >= 0 ? "text-positive" : "text-negative")}</td>
        </tr>`
      )
      .join("");
  }

  document.getElementById("projectionMonthsSelect").addEventListener("change", (e) => {
    state.projectionMonths = Number(e.target.value);
    loadCards();
  });
  document.getElementById("cardTxFilterSelect").addEventListener("change", (e) => {
    state.selectedCardId = e.target.value;
    renderCardTransactions();
  });

  // ------------------------------------------------------------------
  // TAB 3: Extrato / Transactions
  // ------------------------------------------------------------------

  async function ensureAccountsList() {
    if (state.accountsCache) return state.accountsCache;
    const data = await api("/api/accounts");
    state.accountsCache = [
      ...data.liquid_accounts,
      ...data.manual_accounts,
      ...data.wise_accounts,
      ...data.credit_accounts,
    ];
    const sel = document.getElementById("txAccountFilter");
    const prev = state.txFilters.account_id;
    sel.innerHTML =
      `<option value="">Todas as contas</option>` +
      state.accountsCache
        .map((a) => `<option value="${a.id}" ${String(a.id) === String(prev) ? "selected" : ""}>${esc(a.institution_name)} · ${esc(a.name)}</option>`)
        .join("");
    return state.accountsCache;
  }

  async function loadTransactions() {
    await ensureAccountsList();
    const f = state.txFilters;
    const qs = new URLSearchParams();
    if (f.search) qs.set("search", f.search);
    if (f.month) qs.set("month", f.month);
    if (f.account_id) qs.set("account_id", f.account_id);
    if (f.category && !f.uncategorizedOnly) qs.set("category", f.category);
    if (f.tx_type) qs.set("tx_type", f.tx_type);
    qs.set("include_transfers", f.hideTransfers ? "false" : "true");
    qs.set("uncategorized_only", f.uncategorizedOnly ? "true" : "false");
    qs.set("page", String(f.page));
    qs.set("page_size", String(f.pageSize));

    const data = await api(`/api/transactions?${qs.toString()}`);
    state.categoriesCache = data.categories || [];
    updateUncatBadge(data.uncategorized_count);

    const catSel = document.getElementById("txCategoryFilter");
    catSel.innerHTML =
      `<option value="">Todas as categorias</option>` +
      `<option value="__uncategorized__" ${f.category === "__uncategorized__" ? "selected" : ""}>Sem categoria</option>` +
      state.categoriesCache
        .map((c) => `<option value="${esc(c)}" ${f.category === c ? "selected" : ""}>${esc(c)}</option>`)
        .join("");

    document.getElementById("chipUncategorized").classList.toggle("active", f.uncategorizedOnly);
    document.getElementById("txSumCount").textContent = String(data.summary.count);
    document.getElementById("txSumIncome").textContent = fmtMoney(data.summary.income_brl);
    document.getElementById("txSumExpenses").textContent = fmtMoney(data.summary.expenses_brl);
    const netEl = document.getElementById("txSumNet");
    netEl.textContent = fmtMoney(data.summary.net_brl);
    netEl.className = `tabular money ${data.summary.net_brl >= 0 ? "text-positive" : "text-negative"}`;

    document.getElementById("txPageInfo").textContent = `Página ${data.page} de ${data.total_pages} (${data.total} itens)`;
    document.getElementById("txPrevBtn").disabled = data.page <= 1;
    document.getElementById("txNextBtn").disabled = data.page >= data.total_pages;

    const tbody = document.getElementById("transactionsBody");
    if (!data.items.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-state">Nenhuma transação encontrada para os filtros atuais.</td></tr>`;
      return;
    }

    tbody.innerHTML = data.items
      .map((t) => {
        const badges = [];
        if (t.is_internal_transfer) badges.push(`<span class="pill pill-cyan">Mov. interna</span>`);
        if (t.installment_number && t.total_installments) {
          badges.push(`<span>${t.installment_number}/${t.total_installments}</span>`);
        }
        if (t.tags && t.tags.length) {
          badges.push(...t.tags.map((tg) => `<span>#${esc(tg)}</span>`));
        }
        const catHtml = t.category
          ? `<span class="pill ${t.category_manual ? "pill-positive" : ""}">${esc(t.category)}${t.category_manual ? " *" : ""}</span>`
          : `<span class="pill pill-amber">Sem categoria</span>`;

        return `
          <tr data-tx-json="${esc(JSON.stringify(t))}">
            <td class="tabular muted">${fmtShortDate(t.date)}</td>
            <td>
              <div class="tx-desc">${esc(t.description || "—")}</div>
              ${badges.length ? `<div class="tx-sub">${badges.join(" ")}</div>` : ""}
            </td>
            <td class="muted">${esc(t.institution_name)}<div class="tx-sub">${esc(t.account_name)}</div></td>
            <td>${catHtml}</td>
            <td class="num">${moneySpan(t.amount, t.currency_code, t.amount >= 0 ? "text-positive" : "text-negative")}</td>
            <td class="actions-col"><button class="btn btn-secondary btn-sm" type="button">Editar</button></td>
          </tr>`;
      })
      .join("");

    tbody.querySelectorAll("tr[data-tx-json]").forEach((row) => {
      row.addEventListener("click", () => {
        const tx = JSON.parse(row.dataset.txJson);
        openEditTxModal(tx);
      });
    });
  }

  function openRuleModal({ existing = null, prefillPattern = "", prefillCategory = "", offerReapply = false, onDone = null } = {}) {
    const isEdit = Boolean(existing);
    const title = isEdit ? "Editar Regra Regex" : "Nova Regra Regex";
    const catList = state.categoriesCache.map((c) => `<option value="${esc(c)}"></option>`).join("");
    openModal(
      title,
      `
      <form id="ruleForm" class="form-grid">
        <div class="form-field">
          <label>Categoria</label>
          <input type="text" name="category" list="ruleCatSuggestions" value="${esc(existing ? existing.category : prefillCategory)}" placeholder="Ex: Hardware & Tech" required>
          <datalist id="ruleCatSuggestions">${catList}</datalist>
        </div>
        <div class="form-field">
          <label>Prioridade (menor = primeiro)</label>
          <input type="number" name="priority" value="${existing ? existing.priority : 35}" min="1" max="9999" required>
        </div>
        <div class="form-field full">
          <label>Padrão Regex (case-insensitive)</label>
          <input type="text" name="pattern" value="${esc(existing ? existing.pattern : prefillPattern)}" placeholder="Ex: \\b(restaurante|lanchonete)\\b" required>
        </div>
        ${isEdit ? `
        <div class="form-field full">
          <label class="toggle-label">
            <input type="checkbox" name="is_active" ${existing.is_active ? "checked" : ""}>
            <span>Regra ativa</span>
          </label>
        </div>` : ""}
        ${offerReapply ? `
        <div class="form-field full">
          <label class="toggle-label">
            <input type="checkbox" name="reapply_now" checked>
            <span>Reaplicar regras automaticamente em todas as transações não manuais</span>
          </label>
        </div>` : ""}
        <div class="form-actions full">
          <button type="button" class="btn btn-secondary" id="cancelRule">Cancelar</button>
          <button type="submit" class="btn btn-primary">${isEdit ? "Salvar Alterações" : "Criar Regra"}</button>
        </div>
      </form>`,
      (body) => {
        body.querySelector("#cancelRule").addEventListener("click", closeModal);
        body.querySelector("#ruleForm").addEventListener("submit", async (e) => {
          e.preventDefault();
          const fd = new FormData(e.target);
          try {
            if (isEdit) {
              await api(`/api/rules/${existing.id}`, {
                method: "PATCH",
                body: JSON.stringify({
                  category: fd.get("category"),
                  priority: Number(fd.get("priority")),
                  pattern: fd.get("pattern"),
                  is_active: Boolean(fd.get("is_active")),
                }),
              });
              toast("Regra atualizada.");
            } else {
              await api("/api/rules", {
                method: "POST",
                body: JSON.stringify({
                  category: fd.get("category"),
                  priority: Number(fd.get("priority")),
                  pattern: fd.get("pattern"),
                }),
              });
              if (offerReapply && Boolean(fd.get("reapply_now"))) {
                const rr = await api("/api/rules/reapply", { method: "POST" });
                toast(
                  `Regra criada e reaplicada (${rr.updated_count} categorizada(s), ${rr.uncategorized_remaining} sem categoria).`
                );
              } else {
                toast("Regra criada.");
              }
            }
            closeModal();
            if (onDone) await onDone();
            else await refreshActiveTab();
          } catch (err) {
            toast(`Erro: ${err.message}`, "error");
          }
        });
      }
    );
  }

  function openEditTxModal(tx) {
    const datalistOpts = state.categoriesCache.map((c) => `<option value="${esc(c)}"></option>`).join("");
    openModal(
      "Editar Transação",
      `
      <form id="editTxForm" class="form-grid">
        <div class="form-field full">
          <label>Descrição</label>
          <input type="text" name="description" value="${esc(tx.description || "")}" required>
        </div>
        <div class="form-field">
          <label>Categoria (marca como manual)</label>
          <input type="text" name="category" id="editTxCatInput" list="catSuggestions" value="${esc(tx.category || "")}" placeholder="Ex: Mercado">
          <datalist id="catSuggestions">${datalistOpts}</datalist>
        </div>
        <div class="form-field">
          <label>Tags (separadas por vírgula)</label>
          <input type="text" name="tags" value="${esc((tx.tags || []).join(", "))}" placeholder="trabalho, viagem">
        </div>
        <div class="form-field full">
          <label class="toggle-label">
            <input type="checkbox" name="is_internal_transfer" ${tx.is_internal_transfer ? "checked" : ""}>
            <span>Movimentação interna / transferência (ignorar em gastos e receitas)</span>
          </label>
        </div>
        <div class="form-field full">
          <div class="muted">Conta: ${esc(tx.institution_name)} — ${esc(tx.account_name)} · Data: ${fmtShortDate(tx.date)} · Valor: ${moneySpan(tx.amount, tx.currency_code)}</div>
        </div>
        <div class="form-actions split full">
          <button type="button" class="btn btn-secondary btn-sm" id="createRuleFromTxBtn">Criar regra para este estabelecimento</button>
          <div style="display:flex;gap:8px;">
            <button type="button" class="btn btn-secondary" id="cancelEditTx">Cancelar</button>
            <button type="submit" class="btn btn-primary">Salvar</button>
          </div>
        </div>
      </form>`,
      (body) => {
        body.querySelector("#cancelEditTx").addEventListener("click", closeModal);
        body.querySelector("#createRuleFromTxBtn").addEventListener("click", () => {
          const currentDesc = body.querySelector("input[name='description']").value || tx.description;
          const currentCat = body.querySelector("#editTxCatInput").value || tx.category || "";
          openRuleModal({
            prefillPattern: buildRegexFromDescription(currentDesc),
            prefillCategory: currentCat,
            offerReapply: true,
            onDone: () => loadTransactions(),
          });
        });
        body.querySelector("#editTxForm").addEventListener("submit", async (e) => {
          e.preventDefault();
          const fd = new FormData(e.target);
          const tags = String(fd.get("tags") || "")
            .split(",")
            .map((s) => s.trim())
            .filter(Boolean);
          try {
            await api(`/api/transactions/${tx.id}`, {
              method: "PATCH",
              body: JSON.stringify({
                description: fd.get("description"),
                category: fd.get("category") || "",
                tags,
                is_internal_transfer: Boolean(fd.get("is_internal_transfer")),
              }),
            });
            toast("Transação atualizada.");
            closeModal();
            loadTransactions();
          } catch (err) {
            toast(`Erro ao salvar: ${err.message}`, "error");
          }
        });
      }
    );
  }

  function openManualTxModal() {
    const today = todayLocalIso();
    const catOpts = state.categoriesCache.map((c) => `<option value="${esc(c)}"></option>`).join("");
    openModal(
      "Novo Lançamento Manual",
      `
      <form id="manualTxForm" class="form-grid">
        <div class="form-field">
          <label>Data</label>
          <input type="date" name="date" value="${today}" required>
        </div>
        <div class="form-field">
          <label>Tipo</label>
          <select name="tx_type">
            <option value="DEBIT">Saída (Despesa)</option>
            <option value="CREDIT">Entrada (Receita)</option>
          </select>
        </div>
        <div class="form-field full">
          <label>Descrição</label>
          <input type="text" name="description" placeholder="Ex: Assinatura PayPal" required>
        </div>
        <div class="form-field">
          <label>Valor</label>
          <input type="number" step="0.01" min="0.01" name="amount" required>
        </div>
        <div class="form-field">
          <label>Moeda</label>
          <select name="currency_code">
            <option value="BRL">BRL</option>
            <option value="USD">USD</option>
            <option value="EUR">EUR</option>
          </select>
        </div>
        <div class="form-field">
          <label>Conta (cria se não existir)</label>
          <input type="text" name="account_name" value="PayPal" required>
        </div>
        <div class="form-field">
          <label>Categoria (opcional)</label>
          <input type="text" name="category" list="manualCatList" placeholder="Auto pelas regras">
          <datalist id="manualCatList">${catOpts}</datalist>
        </div>
        <div class="form-actions full">
          <button type="button" class="btn btn-secondary" id="cancelManualTx">Cancelar</button>
          <button type="submit" class="btn btn-primary">Criar Lançamento</button>
        </div>
      </form>`,
      (body) => {
        body.querySelector("#cancelManualTx").addEventListener("click", closeModal);
        body.querySelector("#manualTxForm").addEventListener("submit", async (e) => {
          e.preventDefault();
          const fd = new FormData(e.target);
          try {
            await api("/api/transactions/manual", {
              method: "POST",
              body: JSON.stringify({
                date: fd.get("date"),
                tx_type: fd.get("tx_type"),
                description: fd.get("description"),
                amount: Number(fd.get("amount")),
                currency_code: fd.get("currency_code"),
                account_name: fd.get("account_name"),
                category: fd.get("category") || null,
              }),
            });
            state.accountsCache = null;
            toast("Lançamento manual criado.");
            closeModal();
            loadTransactions();
          } catch (err) {
            toast(`Erro: ${err.message}`, "error");
          }
        });
      }
    );
  }

  function openImportCsvModal() {
    openModal(
      "Importar CSV (PayPal / Extrato)",
      `
      <div class="form-grid">
        <div class="form-field">
          <label>Conta destino</label>
          <input type="text" id="csvAccountName" value="PayPal">
        </div>
        <div class="form-field">
          <label>Moeda padrão</label>
          <select id="csvCurrency">
            <option value="BRL">BRL</option>
            <option value="USD">USD</option>
            <option value="EUR">EUR</option>
          </select>
        </div>
        <div class="form-field full">
          <label>Arquivo CSV ou cole o conteúdo</label>
          <input type="file" id="csvFileInput" accept=".csv,text/csv">
        </div>
        <div class="form-field full">
          <textarea id="csvTextArea" rows="6" placeholder="Date,Name,Gross,Currency,Transaction ID&#10;12/12/2026,Adobe,-49.90,BRL,PP-001"></textarea>
        </div>
        <div class="form-field full" id="csvPreviewWrap" hidden>
          <div class="preview-box" id="csvPreviewBox"></div>
        </div>
        <div class="form-actions full">
          <button type="button" class="btn btn-secondary" id="csvPreviewBtn">Pré-visualizar</button>
          <button type="button" class="btn btn-primary" id="csvImportBtn" disabled>Importar Novos</button>
        </div>
      </div>`,
      (body) => {
        const fileInput = body.querySelector("#csvFileInput");
        const textArea = body.querySelector("#csvTextArea");
        const previewBtn = body.querySelector("#csvPreviewBtn");
        const importBtn = body.querySelector("#csvImportBtn");
        const previewWrap = body.querySelector("#csvPreviewWrap");
        const previewBox = body.querySelector("#csvPreviewBox");

        fileInput.addEventListener("change", async (e) => {
          const file = e.target.files?.[0];
          if (!file) return;
          textArea.value = await file.text();
          importBtn.disabled = true;
        });

        previewBtn.addEventListener("click", async () => {
          const content = textArea.value.trim();
          if (!content) return toast("Cole ou selecione um CSV.", "warning");
          try {
            const res = await api("/api/transactions/import-csv", {
              method: "POST",
              body: JSON.stringify({
                csv_content: content,
                account_name: body.querySelector("#csvAccountName").value || "PayPal",
                currency_code: body.querySelector("#csvCurrency").value || "BRL",
                preview: true,
              }),
            });
            previewWrap.hidden = false;
            previewBox.innerHTML = `
              <div style="margin-bottom:8px;">
                <strong>${res.new_count}</strong> nova(s) · <strong>${res.duplicate_count}</strong> duplicada(s) · <strong>${res.skipped_count}</strong> ignorada(s)
              </div>
              <table class="data-table">
                <thead><tr><th>Data</th><th>Descrição</th><th class="num">Valor</th><th>Status</th></tr></thead>
                <tbody>
                  ${res.rows
                    .slice(0, 20)
                    .map(
                      (r) => `
                      <tr class="${r.is_duplicate ? "zero-row" : ""}">
                        <td class="tabular">${fmtShortDate(r.date)}</td>
                        <td>${esc(r.description)}</td>
                        <td class="num">${moneySpan(r.amount, r.currency_code)}</td>
                        <td>${r.is_duplicate ? '<span class="pill">Duplicada</span>' : '<span class="pill pill-positive">Nova</span>'}</td>
                      </tr>`
                    )
                    .join("")}
                </tbody>
              </table>`;
            importBtn.disabled = res.new_count === 0;
          } catch (err) {
            toast(`Erro no CSV: ${err.message}`, "error");
          }
        });

        importBtn.addEventListener("click", async () => {
          try {
            const res = await api("/api/transactions/import-csv", {
              method: "POST",
              body: JSON.stringify({
                csv_content: textArea.value.trim(),
                account_name: body.querySelector("#csvAccountName").value || "PayPal",
                currency_code: body.querySelector("#csvCurrency").value || "BRL",
                preview: false,
              }),
            });
            state.accountsCache = null;
            toast(`${res.imported_count} importada(s), ${res.duplicate_count} duplicada(s) ignorada(s).`);
            closeModal();
            loadTransactions();
          } catch (err) {
            toast(`Erro na importação: ${err.message}`, "error");
          }
        });
      }
    );
  }

  let searchTimer = null;
  document.getElementById("txSearchInput").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.txFilters.search = e.target.value.trim();
      state.txFilters.page = 1;
      loadTransactions();
    }, 260);
  });
  document.getElementById("txMonthFilter").addEventListener("change", (e) => {
    state.txFilters.month = e.target.value;
    state.txFilters.page = 1;
    loadTransactions();
  });
  document.getElementById("txAccountFilter").addEventListener("change", (e) => {
    state.txFilters.account_id = e.target.value;
    state.txFilters.page = 1;
    loadTransactions();
  });
  document.getElementById("txCategoryFilter").addEventListener("change", (e) => {
    state.txFilters.category = e.target.value;
    if (e.target.value) state.txFilters.uncategorizedOnly = false;
    state.txFilters.page = 1;
    loadTransactions();
  });
  document.getElementById("txTypeFilter").addEventListener("change", (e) => {
    state.txFilters.tx_type = e.target.value;
    state.txFilters.page = 1;
    loadTransactions();
  });
  document.getElementById("chipUncategorized").addEventListener("click", () => {
    state.txFilters.uncategorizedOnly = !state.txFilters.uncategorizedOnly;
    if (state.txFilters.uncategorizedOnly) state.txFilters.category = "";
    state.txFilters.page = 1;
    loadTransactions();
  });
  document.getElementById("toggleHideTransfers").addEventListener("change", (e) => {
    state.txFilters.hideTransfers = e.target.checked;
    state.txFilters.page = 1;
    loadTransactions();
  });
  document.getElementById("txPrevBtn").addEventListener("click", () => {
    if (state.txFilters.page > 1) {
      state.txFilters.page -= 1;
      loadTransactions();
    }
  });
  document.getElementById("txNextBtn").addEventListener("click", () => {
    state.txFilters.page += 1;
    loadTransactions();
  });
  document.getElementById("openManualTxBtn").addEventListener("click", openManualTxModal);
  document.getElementById("openImportCsvBtn").addEventListener("click", openImportCsvModal);
  document.getElementById("exportCsvBtn").addEventListener("click", () => {
    const f = state.txFilters;
    const qs = new URLSearchParams();
    if (f.search) qs.set("search", f.search);
    if (f.month) qs.set("month", f.month);
    if (f.account_id) qs.set("account_id", f.account_id);
    if (f.category && !f.uncategorizedOnly) qs.set("category", f.category);
    if (f.tx_type) qs.set("tx_type", f.tx_type);
    qs.set("include_transfers", f.hideTransfers ? "false" : "true");
    qs.set("uncategorized_only", f.uncategorizedOnly ? "true" : "false");
    const link = document.createElement("a");
    link.href = `/api/transactions/export?${qs.toString()}`;
    link.download = f.month ? `zt-financas-extrato-${f.month}.csv` : "zt-financas-extrato.csv";
    document.body.appendChild(link);
    link.click();
    link.remove();
    toast("Exportação CSV iniciada.");
  });

  // ------------------------------------------------------------------
  // TAB 4: Cofrinhos & Contas
  // ------------------------------------------------------------------

  async function loadAccountsAndInvestments() {
    const [accData, invData] = await Promise.all([
      api("/api/accounts"),
      api(`/api/investments?include_zero=${state.includeZeroInv ? "true" : "false"}`),
    ]);

    const liquidAll = [...accData.liquid_accounts, ...accData.manual_accounts];
    document.getElementById("accountsLiquidTotal").textContent = fmtMoney(
      accData.totals.liquid_brl + accData.totals.manual_brl
    );
    const liquidList = document.getElementById("liquidAccountsList");
    if (!liquidAll.length) {
      liquidList.innerHTML = `<div class="empty-state">Nenhuma conta bancária encontrada.</div>`;
    } else {
      liquidList.innerHTML = liquidAll
        .map(
          (a) => `
          <div class="list-row">
            <div class="list-row-top">
              <div>
                <div class="list-row-title">${esc(a.institution_name)}</div>
                <div class="list-row-sub">${esc(a.name)} · ${esc(a.source)}</div>
              </div>
              <div class="list-row-value tabular">${moneySpan(a.balance, a.currency_code, a.balance_brl >= 0 ? "text-positive" : "text-negative")}</div>
            </div>
          </div>`
        )
        .join("");
    }

    document.getElementById("accountsWiseTotal").textContent = fmtMoney(accData.totals.wise_brl);
    const wiseList = document.getElementById("wiseAccountsList");
    if (!accData.wise_accounts.length) {
      wiseList.innerHTML = `<div class="empty-state">Nenhum saldo Wise sincronizado.</div>`;
    } else {
      wiseList.innerHTML = accData.wise_accounts
        .map((w) => {
          const fxSub =
            w.currency_code === "BRL"
              ? "Moeda base"
              : w.fx_rate
                ? `Câmbio ${Number(w.fx_rate).toFixed(4)} → ${moneySpan(w.balance_brl)}`
                : "Sem cotação BRL";
          return `
            <div class="list-row">
              <div class="list-row-top">
                <div>
                  <div class="list-row-title">${esc(w.name)}</div>
                  <div class="list-row-sub">${esc(w.subtype || "STANDARD")} · ${fxSub}</div>
                </div>
                <div class="list-row-value tabular">${moneySpan(w.balance, w.currency_code, "text-cyan")}</div>
              </div>
            </div>`;
        })
        .join("");
    }

    document.getElementById("investmentsTotalPill").textContent = fmtMoney(invData.total_brl);
    document.getElementById("investmentsSubtitle").textContent = invData.include_zero
      ? `Exibindo ${invData.total_count} registro(s) (${invData.active_count} ativo(s), ${invData.hidden_zero_count} resgatado(s))`
      : `Exibindo ${invData.active_count} ativo(s) · ${invData.hidden_zero_count} zerado(s) oculto(s)`;

    document.getElementById("toggleZeroInvLabel").textContent =
      `Mostrar resgatados (R$ 0,00) — ${invData.hidden_zero_count}`;
    document.getElementById("toggleShowZeroInv").checked = state.includeZeroInv;

    const groupsEl = document.getElementById("investmentsGroupsContainer");
    if (!invData.groups.length) {
      groupsEl.innerHTML = `<div class="empty-state">Nenhum investimento/cofrinho encontrado.</div>`;
    } else {
      groupsEl.innerHTML = invData.groups
        .map(
          (g) => `
          <div class="inv-group-card">
            <div class="inv-group-head">
              <div>
                <span class="inv-group-name">${esc(g.institution_name)}</span>
                <span class="muted" style="margin-left:8px;">${g.count} item(ns)</span>
              </div>
              <span class="inv-group-total tabular money">${fmtMoney(g.total_brl)}</span>
            </div>
            <div class="table-wrap">
              <table class="data-table">
                <thead>
                  <tr>
                    <th>Nome</th>
                    <th>Tipo</th>
                    <th class="num">Taxa</th>
                    <th class="num">Vencimento</th>
                    <th class="num">Saldo</th>
                  </tr>
                </thead>
                <tbody>
                  ${g.items
                    .map(
                      (i) => `
                      <tr class="${i.balance <= 0 ? "zero-row" : ""}">
                        <td>${esc(i.name)}</td>
                        <td class="muted">${esc([i.investment_type, i.subtype].filter(Boolean).join("/") || "—")}</td>
                        <td class="num muted">${i.annual_rate !== null && Number(i.annual_rate) > 0 ? `${Number(i.annual_rate).toFixed(2)}%` : "—"}</td>
                        <td class="num muted">${i.due_date ? fmtShortDate(i.due_date) : "—"}</td>
                        <td class="num">${moneySpan(i.balance, i.currency_code, i.balance > 0 ? "text-cyan" : "muted")}</td>
                      </tr>`
                    )
                    .join("")}
                </tbody>
              </table>
            </div>
          </div>`
        )
        .join("");
    }
  }

  document.getElementById("toggleShowZeroInv").addEventListener("change", (e) => {
    state.includeZeroInv = e.target.checked;
    loadAccountsAndInvestments();
  });

  // ------------------------------------------------------------------
  // TAB 5: Analytics
  // ------------------------------------------------------------------

  async function loadAnalytics() {
    const qs = new URLSearchParams({ months: String(state.analyticsMonths) });
    if (state.selectedMonth) qs.set("month", state.selectedMonth);
    const data = await api(`/api/analytics?${qs.toString()}`);

    document.getElementById("analyticsCatSubtitle").textContent = fmtMonth(data.selected_month);
    document.getElementById("analyticsHeatSubtitle").textContent = `Gastos diários em ${fmtMonth(data.selected_month)}`;

    const evoChart = ensureChart("analyticsEvolution", "chartAnalyticsEvolution");
    if (evoChart) {
      evoChart.setOption({
        backgroundColor: "transparent",
        tooltip: {
          trigger: "axis",
          backgroundColor: "rgba(15,20,32,0.92)",
          borderColor: "rgba(255,255,255,0.12)",
          textStyle: { color: "#eef2f8", fontSize: 12 },
          valueFormatter: (v) => fmtMoney(v),
        },
        legend: { bottom: 0, textStyle: { color: "#a2aec6", fontSize: 12 } },
        grid: { left: 10, right: 12, top: 14, bottom: 38, containLabel: true },
        xAxis: {
          type: "category",
          data: data.monthly_series.map((m) => fmtMonth(m.month)),
          axisLine: { lineStyle: { color: "rgba(255,255,255,0.08)" } },
          axisLabel: { color: "#a2aec6", fontSize: 11 },
        },
        yAxis: {
          type: "value",
          splitLine: { lineStyle: { color: "rgba(255,255,255,0.05)" } },
          axisLabel: { color: "#6e7b96", fontSize: 11 },
        },
        series: [
          { name: "Entradas", type: "bar", barMaxWidth: 18, itemStyle: { color: "#10b981", borderRadius: [4, 4, 0, 0] }, data: data.monthly_series.map((m) => m.income) },
          { name: "Saídas", type: "bar", barMaxWidth: 18, itemStyle: { color: "#f06565", borderRadius: [4, 4, 0, 0] }, data: data.monthly_series.map((m) => m.expenses) },
          { name: "Saldo Líquido", type: "line", smooth: true, symbolSize: 6, lineStyle: { color: "#38bdf8", width: 2.5 }, itemStyle: { color: "#38bdf8" }, data: data.monthly_series.map((m) => m.net) },
        ],
      });
    }

    const catChart = ensureChart("analyticsCategories", "chartAnalyticsCategories");
    if (catChart) {
      const cats = data.category_distribution.slice(0, 10).reverse();
      catChart.clear();
      if (!cats.length) {
        catChart.setOption({
          title: {
            text: "Sem gastos reais no mês",
            left: "center",
            top: "center",
            textStyle: { color: "#6e7b96", fontSize: 13, fontWeight: "normal" },
          },
        });
      } else {
        catChart.setOption({
          backgroundColor: "transparent",
          tooltip: {
            trigger: "axis",
            axisPointer: { type: "shadow" },
            backgroundColor: "rgba(15,20,32,0.92)",
            borderColor: "rgba(255,255,255,0.12)",
            textStyle: { color: "#eef2f8", fontSize: 12 },
            valueFormatter: (v) => fmtMoney(v),
          },
          grid: { left: 8, right: 20, top: 10, bottom: 18, containLabel: true },
          xAxis: { type: "value", splitLine: { lineStyle: { color: "rgba(255,255,255,0.05)" } }, axisLabel: { color: "#6e7b96", fontSize: 11 } },
          yAxis: {
            type: "category",
            data: cats.map((c) => c.category),
            axisLine: { show: false },
            axisTick: { show: false },
            axisLabel: { color: "#eef2f8", fontSize: 12 },
          },
          series: [
            {
              type: "bar",
              barMaxWidth: 18,
              data: cats.map((c, idx) => ({
                value: c.amount,
                itemStyle: { color: CATEGORY_PALETTE[idx % CATEGORY_PALETTE.length], borderRadius: [0, 5, 5, 0] },
              })),
            },
          ],
        });
      }
    }

    const heatChart = ensureChart("analyticsHeatmap", "chartAnalyticsHeatmap");
    if (heatChart) {
      const weekdays = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"];
      const maxWeek = Math.max(...data.daily_heatmap.map((d) => d.week_index), 4);
      const weeks = Array.from({ length: maxWeek + 1 }, (_, i) => `Sem ${i + 1}`);
      const maxAmt = Math.max(...data.daily_heatmap.map((d) => d.amount), 10);

      heatChart.setOption({
        backgroundColor: "transparent",
        tooltip: {
          position: "top",
          backgroundColor: "rgba(15,20,32,0.92)",
          borderColor: "rgba(255,255,255,0.12)",
          textStyle: { color: "#eef2f8", fontSize: 12 },
          formatter: (p) => {
            const d = p.data.meta;
            return `${fmtShortDate(d.date)}<br/><strong>${fmtMoney(d.amount)}</strong> (${d.count} saída(s))`;
          },
        },
        grid: { left: 48, right: 16, top: 10, bottom: 28 },
        xAxis: {
          type: "category",
          data: weekdays,
          axisLine: { show: false },
          axisTick: { show: false },
          axisLabel: { color: "#a2aec6", fontSize: 11.5 },
        },
        yAxis: {
          type: "category",
          data: weeks.reverse(),
          axisLine: { show: false },
          axisTick: { show: false },
          axisLabel: { color: "#6e7b96", fontSize: 11 },
        },
        visualMap: {
          min: 0,
          max: maxAmt,
          show: false,
          inRange: { color: ["#111726", "#134e4a", "#0f766e", "#10b981", "#f59e0b", "#f06565"] },
        },
        series: [
          {
            type: "heatmap",
            data: data.daily_heatmap.map((d) => ({
              value: [d.weekday, maxWeek - d.week_index, d.amount],
              meta: d,
            })),
            label: {
              show: true,
              formatter: (p) => String(p.data.meta.day),
              color: "#eef2f8",
              fontSize: 11,
            },
            itemStyle: { borderColor: "#0c101a", borderWidth: 3, borderRadius: 6 },
          },
        ],
      });
    }

    const merchBody = document.getElementById("topMerchantsBody");
    if (!data.top_merchants.length) {
      merchBody.innerHTML = `<tr><td colspan="4" class="empty-state">Sem gastos no período.</td></tr>`;
    } else {
      merchBody.innerHTML = data.top_merchants
        .map(
          (m) => `
          <tr>
            <td><div class="tx-desc">${esc(m.merchant)}</div></td>
            <td><span class="pill">${esc(m.category)}</span></td>
            <td class="num muted">${m.count}</td>
            <td class="num">${moneySpan(m.total_amount, "BRL", "text-negative")}</td>
          </tr>`
        )
        .join("");
    }

    const ignoredBtn = document.getElementById("toggleIgnoredRecBtn");
    const ignoredBox = document.getElementById("ignoredRecurringBox");
    const ignoredItems = data.ignored_recurring || [];
    if (ignoredItems.length > 0) {
      ignoredBtn.hidden = false;
      ignoredBtn.textContent = `Ignorados (${ignoredItems.length})`;
      ignoredBox.innerHTML = ignoredItems
        .map(
          (ig) => `
          <div class="ignored-rec-item">
            <span>${esc(ig.label)}</span>
            <button type="button" class="btn btn-secondary btn-sm" data-restore-rec="${esc(ig.pattern_key)}">Restaurar</button>
          </div>`
        )
        .join("");
      ignoredBox.querySelectorAll("[data-restore-rec]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const key = btn.dataset.restoreRec;
          await api(`/api/analytics/recurring/ignore/${encodeURIComponent(key)}`, {
            method: "DELETE",
          });
          toast("Item restaurado em recorrentes.");
          loadAnalytics();
        });
      });
    } else {
      ignoredBtn.hidden = true;
      ignoredBox.hidden = true;
      ignoredBox.innerHTML = "";
    }

    const recBody = document.getElementById("recurringExpensesBody");
    if (!data.recurring_expenses.length) {
      recBody.innerHTML = `<tr><td colspan="5" class="empty-state">Nenhuma despesa recorrente detectada ainda.</td></tr>`;
    } else {
      recBody.innerHTML = data.recurring_expenses
        .map(
          (r) => `
          <tr>
            <td><div class="tx-desc">${esc(r.merchant)}</div><div class="tx-sub">${esc(r.category)} · últ. ${fmtShortDate(r.last_date)}</div></td>
            <td class="num">${r.months_count}</td>
            <td class="num">${moneySpan(r.avg_amount)}</td>
            <td class="num">${moneySpan(r.estimated_annual, "BRL", "text-amber")}</td>
            <td class="actions-col"><button type="button" class="btn btn-secondary btn-sm" data-ignore-rec="${esc(r.pattern_key)}" data-ignore-label="${esc(r.merchant)}">Ignorar</button></td>
          </tr>`
        )
        .join("");

      recBody.querySelectorAll("[data-ignore-rec]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          await api("/api/analytics/recurring/ignore", {
            method: "POST",
            body: JSON.stringify({
              pattern_key: btn.dataset.ignoreRec,
              label: btn.dataset.ignoreLabel,
            }),
          });
          toast("Item ocultado de recorrentes.");
          loadAnalytics();
        });
      });
    }
  }

  document.getElementById("toggleIgnoredRecBtn").addEventListener("click", () => {
    const box = document.getElementById("ignoredRecurringBox");
    box.hidden = !box.hidden;
  });

  document.getElementById("analyticsMonthsSegmented").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-months]");
    if (!btn) return;
    state.analyticsMonths = Number(btn.dataset.months);
    document.querySelectorAll("#analyticsMonthsSegmented .seg-btn").forEach((b) => {
      b.classList.toggle("active", b === btn);
    });
    loadAnalytics();
  });

  // ------------------------------------------------------------------
  // TAB 6: Planejamento & Regras
  // ------------------------------------------------------------------

  async function loadPlanning() {
    const mq = state.selectedMonth ? `?month=${encodeURIComponent(state.selectedMonth)}` : "";
    const [budgets, goals, rules, logs, alertStatus] = await Promise.all([
      api(`/api/budgets${mq}`),
      api("/api/goals"),
      api("/api/rules"),
      api("/api/sync/logs?limit=15"),
      api("/api/alerts/status"),
    ]);

    // Kura Telegram Alerts card
    const kuraPill = document.getElementById("kuraStatusPill");
    const kuraSub = document.getElementById("kuraSubtitle");
    const testBtn = document.getElementById("sendTestAlertBtn");
    if (alertStatus.enabled && alertStatus.configured) {
      kuraPill.textContent = "Ativo";
      kuraPill.className = "pill pill-positive";
      kuraSub.textContent = alertStatus.has_public_url
        ? "Bot conectado · botão inline ativo"
        : "Bot conectado · URL pública não configurada";
    } else if (alertStatus.configured) {
      kuraPill.textContent = "Pausado";
      kuraPill.className = "pill pill-amber";
      kuraSub.textContent = "Configurado, mas ALERTS_ENABLED=false";
    } else {
      kuraPill.textContent = "Não configurado";
      kuraPill.className = "pill";
      kuraSub.textContent = "Defina TELEGRAM_BOT_TOKEN e TELEGRAM_CHAT_ID no .env";
    }
    testBtn.disabled = !alertStatus.configured;
    document.getElementById("kuraThreshold").textContent = fmtMoney(alertStatus.high_spend_threshold_brl);
    document.getElementById("kuraTotalSent").textContent = String(alertStatus.total_sent || 0);
    document.getElementById("kuraLastAlert").textContent = alertStatus.last_alert
      ? `${fmtDateTime(alertStatus.last_alert.sent_at)} · ${alertStatus.last_alert.payload_summary || alertStatus.last_alert.alert_type}`
      : "Nenhum ainda";

    const bList = document.getElementById("budgetsList");
    if (!budgets.items.length) {
      bList.innerHTML = `<div class="empty-state">Nenhum orçamento cadastrado.</div>`;
    } else {
      bList.innerHTML = budgets.items
        .map((b) => {
          const pct = Math.min(100, b.pct_used);
          const barClass = b.pace_status === "exceeded" ? "danger" : b.pace_status === "warning" ? "warning" : "";
          const badgeClass = b.pace_status === "exceeded" ? "pill-negative" : b.pace_status === "warning" ? "pill-amber" : "pill-positive";
          const badgeText = b.pace_status === "exceeded" ? "Estourado" : b.pace_status === "warning" ? "Alerta de ritmo" : "Dentro";
          return `
            <div class="list-row" data-budget-json="${esc(JSON.stringify(b))}">
              <div class="list-row-top">
                <div>
                  <div class="list-row-title">${esc(b.category)}</div>
                  <div class="list-row-sub tabular">${moneySpan(b.spent)} de ${moneySpan(b.monthly_limit, b.currency_code)} · proj. ${moneySpan(b.projected_spent)} (${b.pct_used}%)</div>
                </div>
                <span class="pill ${badgeClass}">${badgeText}</span>
              </div>
              <div class="progress-track"><div class="progress-fill ${barClass}" style="width:${pct}%"></div></div>
              <div class="list-row-actions">
                <button class="btn btn-secondary btn-sm" data-edit-budget="${b.id}">Editar</button>
                <button class="btn btn-danger btn-sm" data-del-budget="${b.id}">Excluir</button>
              </div>
            </div>`;
        })
        .join("");

      bList.querySelectorAll("[data-edit-budget]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const budget = JSON.parse(btn.closest("[data-budget-json]").dataset.budgetJson);
          openBudgetModal(budget);
        });
      });

      bList.querySelectorAll("[data-del-budget]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          await api(`/api/budgets/${btn.dataset.delBudget}`, { method: "DELETE" });
          toast("Orçamento removido.");
          loadPlanning();
        });
      });
    }

    const gList = document.getElementById("goalsList");
    if (!goals.items.length) {
      gList.innerHTML = `<div class="empty-state">Nenhuma meta cadastrada.</div>`;
    } else {
      gList.innerHTML = goals.items
        .map(
          (g) => `
          <div class="list-row" data-goal-json="${esc(JSON.stringify(g))}">
            <div class="list-row-top">
              <div>
                <div class="list-row-title">${esc(g.name)}</div>
                <div class="list-row-sub tabular">
                  ${moneySpan(g.effective_current_amount)} / ${moneySpan(g.target_amount)}
                  ${g.target_date ? ` · alvo ${fmtShortDate(g.target_date)}` : ""}
                  ${g.linked_investment_filter ? ` · filtro "${esc(g.linked_investment_filter)}"` : ""}
                </div>
              </div>
              <span class="pill ${g.status === "completed" ? "pill-positive" : g.status === "paused" ? "pill-amber" : "pill-cyan"} tabular">${g.progress_pct}%</span>
            </div>
            <div class="progress-track"><div class="progress-fill cyan" style="width:${Math.min(100, g.progress_pct)}%"></div></div>
            <div class="list-row-actions">
              <button class="btn btn-secondary btn-sm" data-edit-goal="${g.id}">Atualizar</button>
              <button class="btn btn-danger btn-sm" data-del-goal="${g.id}">Excluir</button>
            </div>
          </div>`
        )
        .join("");

      gList.querySelectorAll("[data-edit-goal]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const goal = JSON.parse(btn.closest("[data-goal-json]").dataset.goalJson);
          openGoalModal(goal);
        });
      });

      gList.querySelectorAll("[data-del-goal]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          await api(`/api/goals/${btn.dataset.delGoal}`, { method: "DELETE" });
          toast("Meta removida.");
          loadPlanning();
        });
      });
    }

    const rBody = document.getElementById("rulesBody");
    rBody.innerHTML = rules.items
      .map(
        (r) => `
        <tr data-rule-json="${esc(JSON.stringify(r))}">
          <td class="num">${r.priority}</td>
          <td><span class="pill">${esc(r.category)}</span></td>
          <td><span class="mono-code">${esc(r.pattern)}</span></td>
          <td>${r.is_active ? '<span class="pill pill-positive">Ativa</span>' : '<span class="pill">Inativa</span>'}</td>
          <td class="actions-col rule-actions-col">
            <div class="rule-actions">
              <button class="btn btn-secondary btn-sm" data-edit-rule="${r.id}">Editar</button>
              <button class="btn btn-secondary btn-sm" data-toggle-rule="${r.id}">${r.is_active ? "Pausar" : "Ativar"}</button>
              <button class="btn btn-danger btn-sm" data-del-rule="${r.id}">Excluir</button>
            </div>
          </td>
        </tr>`
      )
      .join("");

    rBody.querySelectorAll("[data-edit-rule]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const rule = JSON.parse(btn.closest("tr").dataset.ruleJson);
        openRuleModal({ existing: rule, onDone: () => loadPlanning() });
      });
    });

    rBody.querySelectorAll("[data-toggle-rule]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const rule = JSON.parse(btn.closest("tr").dataset.ruleJson);
        await api(`/api/rules/${rule.id}`, {
          method: "PATCH",
          body: JSON.stringify({ is_active: !rule.is_active }),
        });
        toast(rule.is_active ? "Regra pausada." : "Regra ativada.");
        loadPlanning();
      });
    });

    rBody.querySelectorAll("[data-del-rule]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await api(`/api/rules/${btn.dataset.delRule}`, { method: "DELETE" });
        toast("Regra removida.");
        loadPlanning();
      });
    });

    const exp = logs.pluggy_key_expiry;
    document.getElementById("pluggyExpirySummary").textContent =
      exp && exp.expires_at
        ? `Chave Pluggy válida até ${fmtShortDate(exp.expires_at)} (${exp.days_remaining} dia(s) restantes)`
        : "Data de expiração da chave Pluggy não configurada";

    const lBody = document.getElementById("syncLogsBody");
    if (!logs.items.length) {
      lBody.innerHTML = `<tr><td colspan="7" class="empty-state">Nenhum log registrado.</td></tr>`;
    } else {
      lBody.innerHTML = logs.items
        .map((l) => {
          const msg = String(l.message || "—");
          const isLong = msg.length > 70;
          const msgHtml = isLong
            ? `<div class="log-msg-wrap" data-log-wrap><span class="log-msg-text" title="${esc(msg)}">${esc(msg)}</span><button type="button" class="log-expand-btn">Ver mais</button></div>`
            : `<span class="muted">${esc(msg)}</span>`;
          return `
            <tr>
              <td class="tabular muted">${fmtDateTime(l.started_at)}</td>
              <td>${esc(l.source)}</td>
              <td><span class="pill ${l.status === "ok" ? "pill-positive" : l.status === "partial" ? "pill-amber" : "pill-negative"}">${esc(l.status)}</span></td>
              <td class="num">${l.accounts_synced}</td>
              <td class="num">${l.investments_synced}</td>
              <td class="num">${l.transactions_new}</td>
              <td class="muted">${msgHtml}</td>
            </tr>`;
        })
        .join("");

      lBody.querySelectorAll(".log-expand-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          const wrap = btn.closest("[data-log-wrap]");
          const expanded = wrap.classList.toggle("expanded");
          btn.textContent = expanded ? "Recolher" : "Ver mais";
        });
      });
    }
  }

  document.getElementById("sendTestAlertBtn").addEventListener("click", async () => {
    const btn = document.getElementById("sendTestAlertBtn");
    btn.disabled = true;
    const origLabel = btn.textContent;
    btn.textContent = "Enviando...";
    try {
      await api("/api/alerts/test", { method: "POST" });
      toast("Alerta de teste enviado no Telegram (Kura).");
      loadPlanning();
    } catch (err) {
      toast(`Falha ao enviar teste: ${err.message}`, "error");
    } finally {
      btn.textContent = origLabel;
      btn.disabled = false;
    }
  });

  document.getElementById("reapplyRulesBtn").addEventListener("click", async () => {
    try {
      const res = await api("/api/rules/reapply", { method: "POST" });
      toast(
        `Reaplicado: ${res.updated_count} categorizada(s), ${res.internal_movements_marked} mov. interna(s), ${res.uncategorized_remaining} sem categoria.`
      );
      loadPlanning();
    } catch (err) {
      toast(`Erro: ${err.message}`, "error");
    }
  });

  function openBudgetModal(existing = null) {
    const isEdit = Boolean(existing);
    openModal(
      isEdit ? "Editar Orçamento Mensal" : "Novo Orçamento Mensal",
      `
      <form id="budgetForm" class="form-grid">
        <div class="form-field full">
          <label>Categoria</label>
          <input type="text" name="category" value="${esc(existing ? existing.category : "")}" placeholder="Ex: Mercado" required>
        </div>
        <div class="form-field">
          <label>Limite Mensal (BRL)</label>
          <input type="number" step="0.01" min="1" name="monthly_limit" value="${existing ? existing.monthly_limit : ""}" required>
        </div>
        <div class="form-field">
          <label>Moeda</label>
          <select name="currency_code">
            <option value="BRL" ${!existing || existing.currency_code === "BRL" ? "selected" : ""}>BRL</option>
          </select>
        </div>
        <div class="form-actions full">
          <button type="button" class="btn btn-secondary" id="cancelBudget">Cancelar</button>
          <button type="submit" class="btn btn-primary">${isEdit ? "Salvar Alterações" : "Salvar"}</button>
        </div>
      </form>`,
      (body) => {
        body.querySelector("#cancelBudget").addEventListener("click", closeModal);
        body.querySelector("#budgetForm").addEventListener("submit", async (e) => {
          e.preventDefault();
          const fd = new FormData(e.target);
          try {
            if (isEdit) {
              await api(`/api/budgets/${existing.id}`, {
                method: "PATCH",
                body: JSON.stringify({
                  category: fd.get("category"),
                  monthly_limit: Number(fd.get("monthly_limit")),
                  currency_code: fd.get("currency_code"),
                }),
              });
              toast("Orçamento atualizado.");
            } else {
              await api("/api/budgets", {
                method: "POST",
                body: JSON.stringify({
                  category: fd.get("category"),
                  monthly_limit: Number(fd.get("monthly_limit")),
                  currency_code: fd.get("currency_code"),
                }),
              });
              toast("Orçamento criado.");
            }
            closeModal();
            loadPlanning();
          } catch (err) {
            toast(`Erro: ${err.message}`, "error");
          }
        });
      }
    );
  }

  function openGoalModal(existing = null) {
    const isEdit = Boolean(existing);
    openModal(
      isEdit ? "Atualizar Meta Financeira" : "Nova Meta Financeira",
      `
      <form id="goalForm" class="form-grid">
        <div class="form-field full">
          <label>Nome da Meta</label>
          <input type="text" name="name" value="${esc(existing ? existing.name : "")}" placeholder="Ex: Reserva de Emergência" required>
        </div>
        <div class="form-field">
          <label>Valor Alvo (BRL)</label>
          <input type="number" step="0.01" min="1" name="target_amount" value="${existing ? existing.target_amount : ""}" required>
        </div>
        <div class="form-field">
          <label>Valor Atual Manual (BRL)</label>
          <input type="number" step="0.01" min="0" name="current_amount" value="${existing ? existing.current_amount : 0}">
        </div>
        <div class="form-field">
          <label>Data Alvo (opcional)</label>
          <input type="date" name="target_date" value="${esc(existing && existing.target_date ? existing.target_date : "")}">
        </div>
        <div class="form-field">
          <label>Filtro de Cofrinhos (opcional)</label>
          <input type="text" name="linked_investment_filter" value="${esc(existing && existing.linked_investment_filter ? existing.linked_investment_filter : "")}" placeholder="Ex: Inter ou CDB">
        </div>
        ${isEdit ? `
        <div class="form-field full">
          <label>Status</label>
          <select name="status">
            <option value="active" ${existing.status === "active" ? "selected" : ""}>Ativa</option>
            <option value="completed" ${existing.status === "completed" ? "selected" : ""}>Concluída</option>
            <option value="paused" ${existing.status === "paused" ? "selected" : ""}>Pausada</option>
          </select>
        </div>` : ""}
        <div class="form-actions full">
          <button type="button" class="btn btn-secondary" id="cancelGoal">Cancelar</button>
          <button type="submit" class="btn btn-primary">${isEdit ? "Salvar Alterações" : "Salvar"}</button>
        </div>
      </form>`,
      (body) => {
        body.querySelector("#cancelGoal").addEventListener("click", closeModal);
        body.querySelector("#goalForm").addEventListener("submit", async (e) => {
          e.preventDefault();
          const fd = new FormData(e.target);
          try {
            const payload = {
              name: fd.get("name"),
              target_amount: Number(fd.get("target_amount")),
              current_amount: Number(fd.get("current_amount") || 0),
              target_date: fd.get("target_date") || null,
              linked_investment_filter: fd.get("linked_investment_filter") || null,
            };
            if (isEdit) {
              payload.status = fd.get("status") || "active";
              await api(`/api/goals/${existing.id}`, {
                method: "PATCH",
                body: JSON.stringify(payload),
              });
              toast("Meta atualizada.");
            } else {
              await api("/api/goals", {
                method: "POST",
                body: JSON.stringify(payload),
              });
              toast("Meta criada.");
            }
            closeModal();
            loadPlanning();
          } catch (err) {
            toast(`Erro: ${err.message}`, "error");
          }
        });
      }
    );
  }

  document.getElementById("openNewBudgetBtn").addEventListener("click", () => openBudgetModal());
  document.getElementById("openNewGoalBtn").addEventListener("click", () => openGoalModal());

  document.getElementById("openNewRuleBtn").addEventListener("click", () => {
    openRuleModal({ onDone: () => loadPlanning() });
  });

  // ------------------------------------------------------------------
  // Bootstrap
  // ------------------------------------------------------------------

  async function refreshActiveTab() {
    try {
      if (state.activeTab === "overview") await loadOverview();
      else if (state.activeTab === "cards") await loadCards();
      else if (state.activeTab === "transactions") await loadTransactions();
      else if (state.activeTab === "accounts") await loadAccountsAndInvestments();
      else if (state.activeTab === "analytics") await loadAnalytics();
      else if (state.activeTab === "planning") await loadPlanning();
    } catch (err) {
      toast(`Erro ao carregar dados: ${err.message}`, "error");
    }
  }

  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }

  refreshActiveTab();
})();
