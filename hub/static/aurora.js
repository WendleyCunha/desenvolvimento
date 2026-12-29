/* ═══════════════════════════════════════════════════════════════════════════
   aurora.js — Kit "Aurora Glass" · Wendley Desenvolvimento
   ───────────────────────────────────────────────────────────────────────────
   window.Aurora = {
     fundo()                      fundo aurora + constelação (leve quando embutido no hub)
     atomo(px, {mini})            HTML da marca (átomo W)
     ATOMO_SVG                    a marca em SVG estático (favicon)
     svg(nome) · orbe(ic, cor)    ícones de traço + ícone brilhante
     modal({...})                 popup de vidro  → {el, fechar}
     toast(html, botoes, opts)    aviso de vidro
     som() · notificar(t, c)      lembrete sonoro + notificação do navegador
     avisarHub(texto)             mostra o aviso também no túnel do hub
     Grade                        widgets que movem e redimensionam
   }
   ═══════════════════════════════════════════════════════════════════════════ */
(() => {
  "use strict";
  const embutido = new URLSearchParams(location.search).has("hub") || window.top !== window;

  /* ══════ API (sempre com o cookie de sessão) ══════ */
  async function api(url, { method = "GET", body } = {}) {
    const r = await fetch(url, { method, credentials: "same-origin", cache: "no-store",
      headers: body !== undefined ? { "Content-Type": "application/json" } : {}, body: body !== undefined ? JSON.stringify(body) : undefined });
    let d = null;
    try { d = await r.json(); } catch (_) {}
    if (!r.ok) { const e = new Error((d && d.detail) || ("HTTP " + r.status)); e.status = r.status; e.dados = d; throw e; }
    return d;
  }

  /* ══════ TEMA — calibração "debaixo d'água" (Configurações → Aparência) ══════
     Fica salvo no navegador (e na sua conta, quando há banco). Toda página do
     hub (túnel, módulos, login) lê a mesma chave e muda junto, ao vivo.     */
  const TEMA_CHAVE = "wd.tema.v1";
  const PRESETS = {
    abismo:   { nome: "Abismo dourado",   desc: "O original: ouro, violeta e ciano",  noite: "#05060a", aur: ["232,179,61", "139,92,246", "34,211,238", "251,113,133"], ouro: ["#e8b33d", "#f5d27a", "#a77a1c"] },
    oceano:   { nome: "Oceano profundo",  desc: "Azul e ciano, como mar aberto",      noite: "#030812", aur: ["34,211,238", "59,130,246", "16,185,129", "99,102,241"],   ouro: ["#38bdf8", "#bae6fd", "#0369a1"] },
    recife:   { nome: "Recife de coral",  desc: "Coral, turquesa e sol",              noite: "#07070c", aur: ["251,113,133", "45,212,191", "251,191,36", "168,85,247"], ouro: ["#fb923c", "#fed7aa", "#c2410c"] },
    lagoa:    { nome: "Lagoa esmeralda",  desc: "Verde-água e luz dourada",           noite: "#030a08", aur: ["52,211,153", "34,211,238", "163,230,53", "232,179,61"],   ouro: ["#34d399", "#a7f3d0", "#047857"] },
    ametista: { nome: "Ametista abissal", desc: "Violeta e magenta profundos",        noite: "#07040d", aur: ["168,85,247", "236,72,153", "99,102,241", "34,211,238"],   ouro: ["#c084fc", "#e9d5ff", "#7e22ce"] },
    polar:    { nome: "Meia-noite polar", desc: "Prata, gelo e azul",                 noite: "#04060a", aur: ["148,163,184", "96,165,250", "226,232,240", "34,211,238"], ouro: ["#cbd5e1", "#f1f5f9", "#64748b"] },
    // ── Águas claras: fundo claro (claro.css) ──
    nuvem:    { claro: true, nome: "Nuvem branca",   desc: "O padrão: branco, lilás e azul (a marca)", noite: "#f7f8fc", aur: ["139,92,246", "59,130,246", "125,211,252", "196,181,253"], ouro: ["#6d4ff5", "#8b7bff", "#3f2fb8"], tinta: "#ffffff" },
    areia:    { claro: true, nome: "Areia dourada",  desc: "Praia ao sol: areia, ouro e turquesa",  noite: "#f6f1e6", aur: ["232,179,61", "56,189,248", "251,146,60", "167,139,250"], ouro: ["#c48a12", "#e3a92e", "#8a5f08"] },
    rasas:    { claro: true, nome: "Águas rasas",    desc: "Piscina natural: ciano e azul-claro",   noite: "#eaf4f8", aur: ["34,211,238", "59,130,246", "45,212,191", "232,179,61"],  ouro: ["#0b8fb2", "#22b5d6", "#075e78"] },
    perola:   { claro: true, nome: "Pérola rosé",    desc: "Madrepérola: rosé, lilás e champanhe",  noite: "#f8f1f4", aur: ["244,114,182", "167,139,250", "251,191,36", "56,189,248"], ouro: ["#c03f78", "#e0659c", "#86214f"] },
    // ── Retrô: claro, liso e estático (retro.css) — sem vidro, brilho nem animação ──
    retro:    { claro: true, retro: true, nome: "Retrô", desc: "Liso, claro e sem efeitos: só o essencial", noite: "#f4f5f7", aur: ["148,163,184", "148,163,184", "148,163,184", "148,163,184"], ouro: ["#1f2328", "#374151", "#111827"] },
    // ── Eduking: vidro, ouro, preto e branco (eduking.css) — claro e escuro, troca no sol/lua do topo ──
    eduking:      { claro: true, eduking: true, par: "edukingNoite", nome: "Eduking · claro", desc: "Vidro claro, ouro e preto — menu oculto na bolinha", noite: "#efefef", aur: ["240,203,78", "210,174,52", "247,230,163", "240,203,78"], ouro: ["#f0cb4e", "#a37a0c", "#7a5a06"] },
    edukingNoite: { eduking: true, par: "eduking", nome: "Eduking · escuro", desc: "Vidro escuro, ouro e branco — menu oculto na bolinha", noite: "#09090b", aur: ["240,203,78", "210,174,52", "247,230,163", "240,203,78"], ouro: ["#f0cb4e", "#f7e6a3", "#d2ae34"] },
    nevoa:    { claro: true, nome: "Névoa da manhã", desc: "Branco gelo, índigo suave e prata",     noite: "#eef1f7", aur: ["148,163,184", "99,102,241", "34,211,238", "232,179,61"],  ouro: ["#4c5bd4", "#6f7ce6", "#3237a6"] },
  };
  const TEMA_PADRAO = { v: 2, preset: "nuvem", prof: 0, aur: 0.55, vidro: 0.34, blur: 22, vel: 1, luz: 0, part: 1, grao: 0.06, leve: false };
  const hexRgb = (h) => { const m = h.replace("#", ""), n = parseInt(m.length === 3 ? m.split("").map((x) => x + x).join("") : m, 16); return [(n >> 16) & 255, (n >> 8) & 255, n & 255].join(","); };
  /* dez/2026: o padrão virou claro ("nuvem"). Quem estava no escuro antigo só por ser o padrão (v1) passa para o claro;
     quem escolher o Abismo de novo depois disso fica nele (salva v2). */
  const migrarTema = (t) => (t && t.preset === "abismo" && (t.v || 1) < 2 ? { ...t, preset: "nuvem", v: 2 } : t);
  function carregarTema() {
    try {
      const salvo = JSON.parse(localStorage.getItem(TEMA_CHAVE) || "{}"), m = migrarTema(salvo);
      if (m !== salvo) { try { localStorage.setItem(TEMA_CHAVE, JSON.stringify({ ...TEMA_PADRAO, ...m })); } catch (_) {} }
      return { ...TEMA_PADRAO, ...m };
    } catch (_) { return { ...TEMA_PADRAO }; }
  }
  function aplicarTema(t) {
    t = { ...TEMA_PADRAO, ...t };
    const p = PRESETS[t.preset] || PRESETS.nuvem, r = document.documentElement.style;
    r.setProperty("--noite", p.noite);
    if (p.claro) document.documentElement.setAttribute("data-claro", ""); else document.documentElement.removeAttribute("data-claro");
    if (p.retro) document.documentElement.setAttribute("data-retro", ""); else document.documentElement.removeAttribute("data-retro");
    if (p.eduking) document.documentElement.setAttribute("data-eduking", ""); else document.documentElement.removeAttribute("data-eduking");
    p.aur.forEach((c, i) => r.setProperty("--aur" + (i + 1), c));
    r.setProperty("--ouro", p.ouro[0]); r.setProperty("--ouro2", p.ouro[1]); r.setProperty("--ouro3", p.ouro[2]); r.setProperty("--ouro-rgb", hexRgb(p.ouro[0])); r.setProperty("--sobre-ouro", p.tinta || "#1a1206");
    r.setProperty("--aur-op", t.aur);
    r.setProperty("--vidro-a", (0.02 + 0.16 * t.vidro).toFixed(3)); r.setProperty("--vidro-b", (0.005 + 0.06 * t.vidro).toFixed(3));
    r.setProperty("--vidro-blur", t.blur + "px"); r.setProperty("--vel", t.vel); r.setProperty("--causticas", t.luz);
    r.setProperty("--prof", t.prof); r.setProperty("--grao", t.grao); r.setProperty("--particulas", t.part);
    if (t.leve) {   // Modo leve (Superfície): corta o que mais consome — desfoque, fundo animado e partículas
      document.documentElement.setAttribute("data-leve", "");
      r.setProperty("--vidro-blur", "0px"); r.setProperty("--particulas", "0");
      r.setProperty("--causticas", "0"); r.setProperty("--grao", "0"); r.setProperty("--aur-op", "0");
    } else document.documentElement.removeAttribute("data-leve");
    document.querySelector('meta[name="theme-color"]')?.setAttribute("content", p.noite);
    dispatchEvent(new CustomEvent("wd-tema", { detail: t }));
    return t;
  }
  function salvarTema(t, { conta = true } = {}) {
    t = { ...TEMA_PADRAO, ...t };
    try { localStorage.setItem(TEMA_CHAVE, JSON.stringify(t)); } catch (_) {}
    aplicarTema(t);
    if (conta) { clearTimeout(salvarTema._t); salvarTema._t = setTimeout(() => api("/api/eu/preferencias", { method: "PUT", body: { tema: t } }).catch(() => {}), 900); }
    return t;
  }
  /** Se a conta tem um tema salvo (outro computador), usa ele aqui também. */
  function temaDaConta(prefs) {
    const t = migrarTema(prefs && prefs.tema);
    if (t && JSON.stringify({ ...TEMA_PADRAO, ...t }) !== JSON.stringify(carregarTema())) salvarTema(t, { conta: false });
  }
  aplicarTema(carregarTema());
  addEventListener("storage", (e) => { if (e.key === TEMA_CHAVE) aplicarTema(carregarTema()); });
  /** Eduking: o sol/lua do topo troca entre o claro e o escuro do mesmo tema. */
  const ehEduking = () => !!(PRESETS[carregarTema().preset] || {}).eduking;
  function alternarClaroEscuro() {
    const t = carregarTema(), p = PRESETS[t.preset];
    if (p && p.par) salvarTema({ ...t, preset: p.par });
  }
  const tema = { PRESETS, PADRAO: TEMA_PADRAO, carregar: carregarTema, aplicar: aplicarTema, salvar: salvarTema, daConta: temaDaConta, eduking: ehEduking, alternar: alternarClaroEscuro };

  /* ══════ EDUKING: abas com indicador dourado que DESLIZA até a aba ativa ══════
     Vale para toda barra .nav e .seg do hub (módulos e configurações) quando o
     tema é Eduking. Um <i class="edk-ind"> é posto atrás dos botões e segue o
     .ativo (troca de aba, redimensionar, conteúdo redesenhado). */
  const SEL_ABAS = ".nav, .seg, .nav-cfg";
  let quadroInd = 0;
  function posicionarIndicadores() {
    quadroInd = 0;
    const liga = document.documentElement.hasAttribute("data-eduking");
    document.querySelectorAll(SEL_ABAS).forEach((box) => {
      let ind = box.querySelector(":scope > i.edk-ind");
      if (!liga) { ind?.remove(); return; }
      const at = box.querySelector(":scope > .ativo, :scope > button.ativo");
      if (!ind) { ind = document.createElement("i"); ind.className = "edk-ind"; ind.setAttribute("aria-hidden", "true"); box.prepend(ind); }
      if (!at || !at.offsetWidth) { ind.style.opacity = "0"; return; }
      const novo = !ind.dataset.ok;
      if (novo) ind.style.transition = "none";
      Object.assign(ind.style, { opacity: "1", left: at.offsetLeft + "px", top: at.offsetTop + "px", width: at.offsetWidth + "px", height: at.offsetHeight + "px" });
      const c = getComputedStyle(at).getPropertyValue("--c").trim();
      if (c) ind.style.setProperty("--c", c); else ind.style.removeProperty("--c");
      if (novo) { void ind.offsetWidth; ind.style.transition = ""; ind.dataset.ok = "1"; }
    });
  }
  const agendarInd = () => { if (!quadroInd) quadroInd = requestAnimationFrame(posicionarIndicadores); };
  function ligarIndicadores() {
    new MutationObserver((ms) => {
      if (!document.documentElement.hasAttribute("data-eduking") && !document.querySelector("i.edk-ind")) return;
      for (const m of ms) if (m.type === "childList" ? ![...m.addedNodes].every((n) => n.classList?.contains("edk-ind")) || m.removedNodes.length : true) return agendarInd();
    }).observe(document.body, { subtree: true, childList: true, attributes: true, attributeFilter: ["class", "hidden", "style"] });
    addEventListener("resize", agendarInd); addEventListener("wd-tema", agendarInd);
    document.fonts?.ready.then(agendarInd);
    agendarInd();
  }
  if (document.body) ligarIndicadores(); else document.addEventListener("DOMContentLoaded", ligarIndicadores);

  /* EDUKING: o popup "nasce" do botão/cartão clicado (encolhe ↔ expande) */
  let ORIGEM = null;
  addEventListener("pointerdown", (e) => {
    const alvo = e.target.closest?.("button, a, [role=button], .card-p, .carga, .kpi, tr, .cartao, .linha");
    if (alvo && !alvo.closest(".aur-modal-fundo")) ORIGEM = { r: alvo.getBoundingClientRect(), t: performance.now() };
  }, { capture: true, passive: true });
  const origemRecente = () => (ORIGEM && performance.now() - ORIGEM.t < 1500 ? ORIGEM.r : null);
  function morph(caixa, voltando, o) {
    if (!document.documentElement.hasAttribute("data-eduking") || reduzido || !caixa.animate || !caixa.isConnected) return null;
    const f = caixa.getBoundingClientRect();
    if (!o || !f.width || !f.height) return null;
    const de = { transform: `translate(${o.left - f.left}px,${o.top - f.top}px) scale(${Math.max(o.width / f.width, .05)},${Math.max(o.height / f.height, .05)})`, opacity: .35, borderRadius: "22px" };
    const para = { transform: "none", opacity: 1, borderRadius: getComputedStyle(caixa).borderRadius };
    caixa.style.transformOrigin = "0 0";
    return caixa.animate(voltando ? [para, de] : [de, para], { duration: voltando ? 340 : 560, easing: voltando ? "cubic-bezier(.4,0,.2,1)" : "cubic-bezier(.16,1,.3,1)", fill: "both" });
  }

  /* ══════ LUZ QUE ACOMPANHA O MOUSE (.wg e .luz) ══════ */
  let quadroLuz = 0;
  addEventListener("pointermove", (e) => {
    if (e.pointerType && e.pointerType !== "mouse") return;
    const alvos = [e.target.closest?.(".luz"), e.target.closest?.(".wg")].filter(Boolean);
    if (!alvos.length) return;
    cancelAnimationFrame(quadroLuz);
    quadroLuz = requestAnimationFrame(() => alvos.forEach((el) => {
      const r = el.getBoundingClientRect();
      el.style.setProperty("--mx", (e.clientX - r.left) + "px"); el.style.setProperty("--my", (e.clientY - r.top) + "px");
    }));
  }, { passive: true });
  const reduzido = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  /* ══════ ÍCONES ══════ */
  const ICONES = {
    casa:'<path d="M3 10.5 12 3l9 7.5"/><path d="M5 9.5V20a1 1 0 0 0 1 1h4v-6h4v6h4a1 1 0 0 0 1-1V9.5"/>',
    calendario:'<rect x="3" y="5" width="18" height="16" rx="3"/><path d="M16 3v4M8 3v4M3 10h18"/><path d="M8 14h.01M12 14h.01M16 14h.01M8 17.5h.01M12 17.5h.01"/>',
    grafico:'<path d="M3 3v18h18"/><path d="M7 15l4-4 3 3 6-7"/><path d="M16 7h4v4"/>',
    usuarios:'<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c.6-3.6 3.2-5.5 6.5-5.5s5.9 1.9 6.5 5.5"/><path d="M16 4.6a3.5 3.5 0 0 1 0 6.8M18 14.8c2 .6 3.2 2.3 3.5 5.2"/>',
    usuario:'<circle cx="12" cy="8" r="4"/><path d="M4 21c.8-4 4-6 8-6s7.2 2 8 6"/>',
    dinheiro:'<rect x="2" y="6" width="20" height="12" rx="3"/><circle cx="12" cy="12" r="2.8"/><path d="M6 9.5v5M18 9.5v5"/>',
    ajustes:'<path d="M4 6h9M17 6h3M4 12h3M11 12h9M4 18h11M19 18h1"/><circle cx="15" cy="6" r="2"/><circle cx="9" cy="12" r="2"/><circle cx="17" cy="18" r="2"/>',
    regua:'<path d="M3 16.5 16.5 3 21 7.5 7.5 21z"/><path d="M7.5 12l2 2M10.5 9l2 2M13.5 6l2 2"/>',
    vestido:'<circle cx="12" cy="1.6" r=".7"/><path d="M12 2.3v1.2"/><path d="M9.2 4.2c.9.5 1.8.7 2.8.7s1.9-.2 2.8-.7"/><path d="M9.2 4.2c-.5 1.9.6 3.6 1.7 5.4"/><path d="M14.8 4.2c.5 1.9-.6 3.6-1.7 5.4"/><path d="M14.3 5.3c-1.3 1.2-2.3 2.6-2.7 4.3"/><path d="M10.9 9.6h2.2"/><path d="M10.9 9.6C9.6 12.6 6.7 15.7 3.9 18.6"/><path d="M13.1 9.6c1.3 3 4.2 6.1 7 9"/><path d="M3.9 18.6c1.1 1 2.4 1 3.5-.1 1 1.1 2.3 1.2 3.4.2 1.1 1 2.3 1 3.4 0 1 1.1 2.3 1.1 3.4-.1 1 1 2.2 1 3.3 0"/><path d="M11.4 10c-.2 2.4-1.9 3.6-2.6 5.4-.5 1.2-.9 2.1-1.4 3.1"/><path d="M11.9 10.1c.3 2.2-.7 3.9-.9 5.8-.1 1-.1 1.9-.2 2.8"/><path d="M12.4 10.1c-.1 2.2 1 3.9 1.3 5.8.2 1 .4 1.9.5 2.8"/><path d="M12.8 9.9c.3 2.5 2 3.7 2.8 5.5.5 1.1 1 2.1 1.6 3"/>',
    tesoura:'<circle cx="6" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><path d="M20 4 8.1 15.9M14.5 14.5 20 20M8.1 8.1 12 12"/>',
    caixa:'<path d="M21 8 12 3 3 8v8l9 5 9-5z"/><path d="M3 8l9 5 9-5M12 13v8"/>',
    escudo:'<path d="M12 3l8 3v6c0 5-3.4 8.2-8 9-4.6-.8-8-4-8-9V6z"/><path d="M9 12l2 2 4-4"/>',
    raio:'<path d="M13 2 4 14h7l-1 8 9-12h-7z"/>',
    grade:'<rect x="3" y="3" width="7" height="7" rx="2"/><rect x="14" y="3" width="7" height="7" rx="2"/><rect x="3" y="14" width="7" height="7" rx="2"/><rect x="14" y="14" width="7" height="7" rx="2"/>',
    camadas:'<path d="M12 3 2 8l10 5 10-5z"/><path d="M2 13l10 5 10-5"/><path d="M2 18l10 5 10-5" opacity=".5"/>',
    documento:'<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5M9 13h6M9 17h4"/>',
    mapa:'<path d="M9 4 3 6v14l6-2 6 2 6-2V4l-6 2z"/><path d="M9 4v14M15 6v14"/>',
    mensagem:'<path d="M21 12a8 8 0 0 1-11.8 7L3 21l2-6.2A8 8 0 1 1 21 12z"/><path d="M8 11h.01M12 11h.01M16 11h.01"/>',
    globo:'<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c2.5 2.6 3.8 5.6 3.8 9S14.5 18.4 12 21c-2.5-2.6-3.8-5.6-3.8-9S9.5 5.6 12 3z"/>',
    estrela:'<path d="M12 3l2.7 5.6 6.1.9-4.4 4.3 1 6.1L12 17l-5.4 2.9 1-6.1L3.2 9.5l6.1-.9z"/>',
    alvo:'<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1.2"/>',
    coracao:'<path d="M12 20s-7.5-4.6-9.2-9.4C1.6 7.2 3.8 4 7.2 4c2 0 3.6 1.1 4.8 2.8C13.2 5.1 14.8 4 16.8 4c3.4 0 5.6 3.2 4.4 6.6C19.5 15.4 12 20 12 20z"/>',
    relogio:'<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    pasta:'<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
    codigo:'<path d="M8 8l-4 4 4 4M16 8l4 4-4 4M13.5 5l-3 14"/>',
    foguete:'<path d="M5 15c-1.5 1.5-2 4.5-2 6 1.5 0 4.5-.5 6-2"/><path d="M9 15l-3-3c1.5-5 5.5-9 12-9 0 6.5-4 10.5-9 12z"/><circle cx="14.5" cy="9.5" r="1.6"/>',
    sino:'<path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.7 21a2 2 0 0 1-3.4 0"/>',
    check:'<path d="M5 12.5l4.5 4.5L19 7.5"/>',
    mais:'<path d="M12 5v14M5 12h14"/>',
    lixo:'<path d="M4 7h16M10 11v6M14 11v6M5 7l1 12a2 2 0 0 0 2 2h8a2 2 0 0 0 2-2l1-12M9 7V4h6v3"/>',
    lapis:'<path d="M4 20h4L19 9l-4-4L4 16z"/><path d="M13.5 6.5l4 4"/>',
    copiar:'<rect x="8" y="8" width="13" height="13" rx="3"/><path d="M16 8V5a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h3"/>',
    repetir:'<path d="M17 2l4 4-4 4"/><path d="M3 11V9a3 3 0 0 1 3-3h15M7 22l-4-4 4-4"/><path d="M21 13v2a3 3 0 0 1-3 3H3"/>',
    lista:'<path d="M9 6h12M9 12h12M9 18h12"/><path d="M4 6h.01M4 12h.01M4 18h.01"/>',
    kanban:'<rect x="3" y="3" width="18" height="18" rx="3"/><path d="M9 3v18M15 3v18"/><path d="M5.5 7h1M11.5 7h1M17.5 7h1"/>',
    maximizar:'<path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"/>',
    minimizar:'<path d="M4 14h6v6M20 10h-6V4M14 10l7-7M3 21l7-7"/>',
    fechar:'<path d="M6 6l12 12M18 6 6 18"/>',
    busca:'<circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/>',
    baixar:'<path d="M12 3v12M7 10l5 5 5-5M4 21h16"/>',
    subir:'<path d="M12 21V9M7 14l5-5 5 5M4 3h16"/>',
    reticencias:'<path d="M5 12h.01M12 12h.01M19 12h.01"/>',
    seta:'<path d="M5 12h14M13 6l6 6-6 6"/>',
    voltar:'<path d="M15 18l-6-6 6-6"/>',
    avancar:'<path d="M9 18l6-6-6-6"/>',
    adiar:'<circle cx="12" cy="13" r="8"/><path d="M12 9v4l2 2M5 3 2 6M19 3l3 3"/>',
    filtro:'<path d="M3 5h18l-7 8v6l-4 2v-8z"/>',
    widgets:'<rect x="3" y="3" width="8" height="10" rx="2"/><rect x="13" y="3" width="8" height="6" rx="2"/><rect x="13" y="11" width="8" height="10" rx="2"/><rect x="3" y="15" width="8" height="6" rx="2"/>',
    cadeado:'<rect x="4" y="10" width="16" height="11" rx="3"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/>',
    sair:'<path d="M15 4h3a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-3"/><path d="M10 17l5-5-5-5M15 12H4"/>',
    paleta:'<path d="M12 3a9 9 0 1 0 0 18c1.1 0 1.6-.9 1.2-1.9-.5-1 .2-2.1 1.3-2.1H17a4 4 0 0 0 4-4c0-5.5-4-10-9-10z"/><circle cx="7.5" cy="11" r="1.2"/><circle cx="10" cy="7" r="1.2"/><circle cx="15" cy="7.5" r="1.2"/>',
    onda:'<path d="M2 12c2-2 4-2 6 0s4 2 6 0 4-2 6 0"/><path d="M2 17c2-2 4-2 6 0s4 2 6 0 4-2 6 0" opacity=".6"/><path d="M2 7c2-2 4-2 6 0s4 2 6 0 4-2 6 0" opacity=".35"/>',
    onibus:'<rect x="4" y="3" width="16" height="15" rx="3"/><path d="M4 11h16M9 3v8M15 3v8"/><circle cx="8" cy="15" r=".8"/><circle cx="16" cy="15" r=".8"/><path d="M7 18v3M17 18v3"/>',
    chapeu:'<path d="M2 9.5 12 5l10 4.5L12 14z"/><path d="M6 11.5V16c3.5 2.6 8.5 2.6 12 0v-4.5M22 9.5V15"/>',
    atencao:'<path d="M12 3 2 20h20z"/><path d="M12 10v4M12 17h.01"/>',
  };
  const svg = (nome) => `<svg viewBox="0 0 24 24" class="i" aria-hidden="true">${ICONES[nome] || ICONES.documento}</svg>`;
  const orbe = (icone, cor, extra = "") => {
    const k = String(icone || "").toLowerCase();
    return `<span class="orbe ${extra}" style="--c:${cor || "var(--ouro)"};--atraso:-${(Math.random() * 4).toFixed(1)}s">${ICONES[k] ? svg(k) : /^\/[\w./-]+\.(png|svg|webp|jpg)$/i.test(String(icone || "")) ? `<img src="${esc(icone)}" alt="" style="width:72%;height:72%;object-fit:contain;position:relative;z-index:1">` : esc(icone)}</span>`;
  };

  /* ══════ MARCA ══════ */
  /* Marca W "vidro claro": ladrilho branco, W lilás → azul, sombra suave (igual em todo o sistema). */
  const MARCA_SVG = (id) => `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 120" role="img" aria-label="Wendley Desenvolvimento"><defs><linearGradient id="IDt" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#ffffff"/><stop offset="1" stop-color="#e9ecf5"/></linearGradient><linearGradient id="IDe" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#c4b5fd"/><stop offset=".55" stop-color="#8b5cf6"/><stop offset="1" stop-color="#6d28d9"/></linearGradient><linearGradient id="IDd" x1="1" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#7dd3fc"/><stop offset=".5" stop-color="#3b82f6"/><stop offset="1" stop-color="#1d4ed8"/></linearGradient><linearGradient id="IDb" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#fff" stop-opacity=".85"/><stop offset="1" stop-color="#fff" stop-opacity="0"/></linearGradient><radialGradient id="IDh" cx=".5" cy=".95" r=".55"><stop offset="0" stop-color="#8b5cf6" stop-opacity=".28"/><stop offset="1" stop-color="#8b5cf6" stop-opacity="0"/></radialGradient><filter id="IDs" x="-20%" y="-20%" width="140%" height="150%"><feDropShadow dx="0" dy="4" stdDeviation="4" flood-color="#4c3fb0" flood-opacity=".22"/></filter><filter id="IDf" x="-20%" y="-20%" width="140%" height="140%"><feDropShadow dx="0" dy="2.5" stdDeviation="2.2" flood-color="#312e81" flood-opacity=".28"/></filter></defs><ellipse cx="60" cy="110" rx="40" ry="7" fill="url(#IDh)"/><rect x="10" y="8" width="100" height="100" rx="28" fill="url(#IDt)" filter="url(#IDs)"/><rect x="10.75" y="8.75" width="98.5" height="98.5" rx="27.3" fill="none" stroke="#fff" stroke-width="1.5"/><g filter="url(#IDf)" stroke-linecap="round" stroke-linejoin="round" fill="none"><path d="M31 37 L45.5 79 L60 49" stroke="url(#IDe)" stroke-width="13"/><path d="M60 49 L74.5 79 L89 37" stroke="url(#IDd)" stroke-width="13"/></g><path d="M33 38 L44 70" stroke="url(#IDb)" stroke-width="3.2" stroke-linecap="round" fill="none" opacity=".9"/><path d="M62 50 L72 70" stroke="url(#IDb)" stroke-width="3.2" stroke-linecap="round" fill="none" opacity=".8"/><circle cx="89" cy="37" r="3.2" fill="#e0f2fe"/></svg>`.replace(/ID/g, id);
  let _marcaN = 0;
  /* ══════ LOGO DA EMPRESA GERADO PELAS INICIAIS (Configurações → Aparência) ══════
     Cada empresa escolhe 1–3 letras e um estilo; o sistema desenha o logo (vidro, brilho, sombra) e ele
     substitui o W em todo o hub (menu, cabeçalhos, login, ícone da aba). Fica guardado na empresa. */
  const ESTILOS_LOGO = {
    vidro:     { nome: "Vidro",      fundo: ["#ffffff", "#e9ecf5"], letra: ["#8b5cf6", "#3b82f6"], borda: "#fff", sombra: "#4c3fb0" },
    grafite:   { nome: "Grafite",    fundo: ["#3b414e", "#14171e"], letra: ["#ffffff", "#c9cfda"], borda: "rgba(255,255,255,.35)", sombra: "#000" },
    ouro:      { nome: "Ouro",       fundo: ["#1f1a10", "#0b0a07"], letra: ["#f7e3a3", "#c48a12"], borda: "rgba(245,210,122,.55)", sombra: "#6b4a06" },
    aurora:    { nome: "Aurora",     fundo: ["#8b5cf6", "#22d3ee"], letra: ["#ffffff", "#eef6ff"], borda: "rgba(255,255,255,.55)", sombra: "#4c3fb0" },
    oceano:    { nome: "Oceano",     fundo: ["#3b82f6", "#1e3a8a"], letra: ["#ffffff", "#dbeafe"], borda: "rgba(255,255,255,.45)", sombra: "#1e3a8a" },
    esmeralda: { nome: "Esmeralda",  fundo: ["#34d399", "#047857"], letra: ["#ffffff", "#ecfdf5"], borda: "rgba(255,255,255,.45)", sombra: "#065f46" },
    coral:     { nome: "Coral",      fundo: ["#fb7185", "#f59e0b"], letra: ["#ffffff", "#fff7ed"], borda: "rgba(255,255,255,.5)", sombra: "#9a3412" },
    neon:      { nome: "Neon",       fundo: ["#0b1020", "#05060a"], letra: ["#67e8f9", "#a78bfa"], borda: "rgba(103,232,249,.6)", sombra: "#22d3ee", brilho: true },
  };
  const limparIniciais = (t) => String(t || "").normalize("NFD").replace(/[\u0300-\u036f]/g, "").replace(/[^A-Za-z0-9&]/g, "").toUpperCase().slice(0, 3);
  function LOGO_SVG(iniciais, estilo, id) {
    const e = ESTILOS_LOGO[estilo] || ESTILOS_LOGO.vidro, L = limparIniciais(iniciais) || "W";
    const fs = L.length === 1 ? 62 : L.length === 2 ? 48 : 36, ls = L.length === 3 ? -1 : 0;
    const glow = e.brilho ? `<filter id="IDg" x="-50%" y="-50%" width="200%" height="200%"><feGaussianBlur stdDeviation="3" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter>` : "";
    return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 120" role="img" aria-label="${esc(L)}"><defs>
<linearGradient id="IDt" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="${e.fundo[0]}"/><stop offset="1" stop-color="${e.fundo[1]}"/></linearGradient>
<linearGradient id="IDl" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="${e.letra[0]}"/><stop offset="1" stop-color="${e.letra[1]}"/></linearGradient>
<linearGradient id="IDb" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#fff" stop-opacity=".55"/><stop offset="1" stop-color="#fff" stop-opacity="0"/></linearGradient>
<radialGradient id="IDh" cx=".5" cy=".95" r=".55"><stop offset="0" stop-color="${e.sombra}" stop-opacity=".3"/><stop offset="1" stop-color="${e.sombra}" stop-opacity="0"/></radialGradient>
<filter id="IDs" x="-20%" y="-20%" width="140%" height="150%"><feDropShadow dx="0" dy="4" stdDeviation="4" flood-color="${e.sombra}" flood-opacity=".25"/></filter>
<filter id="IDf" x="-20%" y="-20%" width="140%" height="140%"><feDropShadow dx="0" dy="2" stdDeviation="1.6" flood-color="#000" flood-opacity=".25"/></filter>${glow}</defs>
<ellipse cx="60" cy="110" rx="40" ry="7" fill="url(#IDh)"/>
<rect x="10" y="8" width="100" height="100" rx="28" fill="url(#IDt)" filter="url(#IDs)"/>
<path d="M38 9.5h44a27 27 0 0 1 27 27v4c-14-8-34-12-49-12S25 32.5 11 40.5v-4a27 27 0 0 1 27-27z" fill="url(#IDb)"/>
<rect x="10.75" y="8.75" width="98.5" height="98.5" rx="27.3" fill="none" stroke="${e.borda}" stroke-width="1.5"/>
<text x="60" y="${58 + fs * 0.36}" text-anchor="middle" font-family="'Space Grotesk','Inter',system-ui,sans-serif" font-weight="700" font-size="${fs}" letter-spacing="${ls}" fill="url(#IDl)" filter="url(#${e.brilho ? "IDg" : "IDf"})">${esc(L)}</text></svg>`.replace(/ID/g, id);
  }
  /* FONTE ÚNICA DO LOGO: a resposta de /api/marca (a empresa de quem está logado) ou, nos apps públicos,
     a que vem junto da página (Aurora.marca.aplicar(info.marca, false)). Tudo o que mostra a marca —
     .atomo.marca, img[data-marca], ícone da aba, e quem ouve "wd-marca" — desenha a partir daqui.
     Sem logo escolhido: a principal usa o W original; empresa nova já chega com as iniciais dela. */
  const _normMarca = (m) => (m && limparIniciais(m.iniciais) ? { empresa: m.empresa || "", iniciais: limparIniciais(m.iniciais), estilo: ESTILOS_LOGO[m.estilo] ? m.estilo : "vidro" } : null);
  let _marcaMem;   // undefined = ainda não veio do servidor nesta página → vale o que o navegador guardou
  const lerMarca = () => { if (_marcaMem !== undefined) return _marcaMem; try { return _normMarca(JSON.parse(localStorage.getItem("wd.marca") || "null")); } catch (_) { return null; } };
  const svgDaMarca = (id) => { const m = lerMarca(); return m ? LOGO_SVG(m.iniciais, m.estilo, id) : MARCA_SVG(id); };
  const atomo = (px = 44) => `<span class="atomo marca" style="--s:${px}px" aria-hidden="true">${svgDaMarca("wm" + (++_marcaN))}</span>`;
  let ATOMO_SVG = "data:image/svg+xml," + encodeURIComponent(svgDaMarca("f"));
  /** o ícone da aba é sempre o logo da empresa (todas as telas e módulos, não só as que já se atualizaram) */
  function pintarIconeAba() {
    document.querySelectorAll('link[rel="icon"],link[rel="shortcut icon"]').forEach((ic) => { ic.type = "image/svg+xml"; ic.href = ATOMO_SVG; });
  }
  /** troca a marca em tudo o que já está na tela (e no ícone da aba). gravar=false: só nesta página (apps públicos) */
  function aplicarMarca(m, gravar = true) {
    m = _normMarca(m);
    _marcaMem = m;
    if (gravar) { try { if (m) localStorage.setItem("wd.marca", JSON.stringify(m)); else localStorage.removeItem("wd.marca"); } catch (_) {} }
    ATOMO_SVG = "data:image/svg+xml," + encodeURIComponent(svgDaMarca("f"));
    if (window.Aurora) window.Aurora.ATOMO_SVG = ATOMO_SVG;
    document.querySelectorAll(".atomo.marca").forEach((el) => { el.innerHTML = svgDaMarca("wm" + (++_marcaN)); });
    document.querySelectorAll("img[data-marca]").forEach((im) => { im.src = ATOMO_SVG; });
    pintarIconeAba();
    dispatchEvent(new CustomEvent("wd-marca", { detail: m }));
  }
  const marca = { ESTILOS: ESTILOS_LOGO, svg: LOGO_SVG, limpar: limparIniciais, ler: lerMarca, aplicar: aplicarMarca,
    /** o desenho da marca atual (logo da empresa ou o W original), pronto para pôr em qualquer lugar */
    desenho: (id) => svgDaMarca(id || "wd" + (++_marcaN)),
    async carregar() { try { const r = await fetch("/api/marca", { credentials: "same-origin", cache: "no-store" }); if (!r.ok) return; const m = await r.json();
      if (JSON.stringify(_normMarca(m)) !== JSON.stringify(lerMarca()) || _marcaMem === undefined) aplicarMarca(m); } catch (_) {} } };
  if (document.readyState === "loading") addEventListener("DOMContentLoaded", pintarIconeAba, { once: true }); else pintarIconeAba();
  if (!/\/(cliente|motorista|relatorios|entrega|atendimento|pesquisa)(\/|$)/.test(location.pathname)) setTimeout(() => marca.carregar(), 0);
  addEventListener("storage", (e) => { if (e.key === "wd.marca") { _marcaMem = undefined; aplicarMarca(lerMarca(), false); } });   // outra aba/janela do hub trocou o logo

  /* ══════ FUNDO ══════ */
  function fundo() {
    if (embutido) document.body.classList.add("aur-embutido");
    const f = document.createElement("div");
    f.className = "aur-fundo";
    f.setAttribute("aria-hidden", "true");
    f.innerHTML = `<div class="bolha b1"></div><div class="bolha b2"></div><div class="bolha b3"></div><div class="bolha b4"></div><div class="raios"></div><div class="causticas"><i></i><i></i></div><div class="grade"></div>${embutido ? "" : "<canvas></canvas>"}<div class="prof"></div><div class="grao"></div><div class="vinheta"></div>`;
    document.body.prepend(f);
    const cv = f.querySelector("canvas");
    if (cv) constelacao(cv);
  }
  function constelacao(cv) {
    const cx = cv.getContext("2d");
    let W, H, pts = [], rato = { x: -999, y: -999 }, cores = [], linha = "232,179,61";
    const lerCores = () => {
      const cs = getComputedStyle(document.documentElement), v = (n, d) => (cs.getPropertyValue(n).trim() || d);
      linha = v("--ouro-rgb", "232,179,61");
      cores = [linha, v("--aur2", "167,139,250"), v("--aur3", "34,211,238"), "255,255,255"];
    };
    const medir = () => {
      lerCores();
      const dpr = Math.min(devicePixelRatio || 1, 2), dens = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--particulas")) || 0;
      W = innerWidth; H = innerHeight;
      cv.width = W * dpr; cv.height = H * dpr; cx.setTransform(dpr, 0, 0, dpr, 0, 0);
      pts = Array.from({ length: Math.round(Math.min(120, (W * H) / 17000) * dens) }, () => ({
        x: Math.random() * W, y: Math.random() * H, vx: (Math.random() - .5) * .22, vy: (Math.random() - .5) * .22,
        r: Math.random() * 1.5 + .4, c: cores[(Math.random() * 4) | 0], f: Math.random() * 6.3 }));
    };
    const desenhar = () => {
      cx.clearRect(0, 0, W, H);
      for (const p of pts) {
        p.x += p.vx; p.y += p.vy; p.f += .02;
        if (p.x < -10) p.x = W + 10; if (p.x > W + 10) p.x = -10; if (p.y < -10) p.y = H + 10; if (p.y > H + 10) p.y = -10;
        const dx = p.x - rato.x, dy = p.y - rato.y, d = Math.hypot(dx, dy);
        if (d < 140 && d > 0) { p.x += dx / d * .6; p.y += dy / d * .6; }
      }
      for (let i = 0; i < pts.length; i++) for (let j = i + 1; j < pts.length; j++) {
        const a = pts[i], b = pts[j], d = Math.hypot(a.x - b.x, a.y - b.y);
        if (d < 120) { cx.strokeStyle = `rgba(${linha},${(1 - d / 120) * .12})`; cx.lineWidth = .6; cx.beginPath(); cx.moveTo(a.x, a.y); cx.lineTo(b.x, b.y); cx.stroke(); }
      }
      for (const p of pts) {
        cx.fillStyle = `rgba(${p.c},${.35 + Math.sin(p.f) * .3})`; cx.shadowColor = `rgba(${p.c},.9)`; cx.shadowBlur = 8;
        cx.beginPath(); cx.arc(p.x, p.y, p.r, 0, 6.283); cx.fill();
      }
      cx.shadowBlur = 0;
    };
    const laco = () => { if (!document.hidden && pts.length) desenhar(); requestAnimationFrame(laco); };
    medir(); addEventListener("resize", medir); addEventListener("wd-tema", medir);
    addEventListener("pointermove", (e) => { rato.x = e.clientX; rato.y = e.clientY; }, { passive: true });
    reduzido ? desenhar() : laco();
  }

  /* ══════ POPUP DE VIDRO ══════ */
  const pilhaModais = [];   // só o popup do topo responde a Esc / Ctrl+Enter
  function confirmar(texto, { titulo = "Confirmar", rotulo = "Confirmar", perigo = false } = {}) {
    return new Promise((ok) => {
      let resp = false;
      modal({ titulo, icone: perigo ? "atencao" : "check", cor: perigo ? "var(--rosa)" : "", largura: 440,
        html: `<p style="margin:0;color:var(--txt2);line-height:1.6">${texto}</p>`,
        botoes: [{ rotulo: "Cancelar" }, { rotulo, classe: perigo ? "btn perigo" : "btn", principal: true, acao: () => { resp = true; } }],
        aoFechar: () => ok(resp) });
    });
  }
  function modal({ titulo = "", icone = "", cor = "", html = "", largura = 560, botoes = [], esquerda = [], aoAbrir, aoFechar } = {}) {
    const fundoEl = document.createElement("div");
    // popups ocupam a tela inteira; só as confirmações curtas (A.confirmar, ≤ 460 px) continuam como caixinha
    fundoEl.className = "aur-modal-fundo" + (largura > 460 ? " cheia" : "");
    const bt = (b, i, lado) => `<button type="button" class="${b.classe || "btn v"}" data-b="${lado}${i}">${b.icone ? svg(b.icone) : ""}${esc(b.rotulo)}</button>`;
    fundoEl.innerHTML = `<div class="aur-modal vidro vidro-borda-viva" role="dialog" aria-modal="true" aria-label="${esc(titulo)}" style="--larg:${largura}px">
      <div class="aur-modal-cab">${icone ? orbe(icone, cor) : ""}<h3>${esc(titulo)}</h3><button type="button" class="btn-ic" data-fechar aria-label="Fechar">${svg("fechar")}</button></div>
      <div class="aur-modal-corpo">${html}</div>
      ${botoes.length || esquerda.length ? `<div class="aur-modal-pe"><span class="esq">${esquerda.map((b, i) => bt(b, i, "e")).join("")}</span>${botoes.map((b, i) => bt(b, i, "d")).join("")}</div>` : ""}
    </div>`;
    document.body.appendChild(fundoEl);
    const caixa = fundoEl.querySelector(".aur-modal");
    const origem = origemRecente();
    let fechado = false;
    const fechar = () => {
      if (fechado) return; fechado = true;
      const i = pilhaModais.indexOf(fundoEl); if (i >= 0) pilhaModais.splice(i, 1);
      fundoEl.classList.remove("aberto");
      document.removeEventListener("keydown", tecla, true);
      morph(caixa, true, origem);
      setTimeout(() => fundoEl.remove(), 340);
      aoFechar && aoFechar();
    };
    const tecla = (e) => {
      if (pilhaModais[pilhaModais.length - 1] !== fundoEl) return;
      if (e.key === "Escape") { e.stopPropagation(); fechar(); }
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { const p = botoes.findIndex((b) => b.principal); if (p >= 0) { e.preventDefault(); caixa.querySelector(`[data-b="d${p}"]`).click(); } }
    };
    pilhaModais.push(fundoEl);
    document.addEventListener("keydown", tecla, true);
    fundoEl.addEventListener("pointerdown", (e) => { if (e.target === fundoEl) fechar(); });
    caixa.querySelector("[data-fechar]").onclick = fechar;
    const ligar = (lista, lado) => lista.forEach((b, i) => {
      caixa.querySelector(`[data-b="${lado}${i}"]`).onclick = async () => { const r = b.acao ? await b.acao(caixa) : true; if (r !== false) fechar(); };
    });
    ligar(botoes, "d"); ligar(esquerda, "e");
    requestAnimationFrame(() => fundoEl.classList.add("aberto"));
    const anim = morph(caixa, false, origem); if (anim) anim.onfinish = () => { anim.cancel(); caixa.style.transformOrigin = ""; };
    aoAbrir && aoAbrir(caixa);
    setTimeout(() => caixa.querySelector("[autofocus]")?.focus(), 60);
    return { el: caixa, fechar };
  }

  /* ══════ AVISOS ══════ */
  function toast(html, botoes = [], { cor = "", duracao = 5000 } = {}) {
    let box = document.querySelector(".aur-toasts");
    if (!box) { box = document.createElement("div"); box.className = "aur-toasts"; box.setAttribute("aria-live", "polite"); document.body.appendChild(box); }
    const t = document.createElement("div");
    t.className = "aur-toast vidro";
    if (cor) t.style.setProperty("--c", cor);
    t.innerHTML = `<span class="ponto"></span><div class="txt">${html}${botoes.length ? `<div class="bts">${botoes.map((b, i) => `<button type="button" class="btn ${i ? "v " : ""}p" data-i="${i}">${esc(b[0])}</button>`).join("")}</div>` : ""}</div>
      <button type="button" class="btn-ic p" aria-label="Fechar">${svg("fechar")}</button>`;
    const sair = () => { t.classList.add("sai"); setTimeout(() => t.remove(), 300); };
    t.querySelector(".btn-ic").onclick = sair;
    t.querySelectorAll("[data-i]").forEach((b) => (b.onclick = () => { botoes[+b.dataset.i][1](); sair(); }));
    box.appendChild(t);
    if (duracao) setTimeout(sair, duracao);
    return sair;
  }

  /* ══════ SOM + NOTIFICAÇÃO ══════ */
  let ctxSom;
  function som() {
    try {
      ctxSom = ctxSom || new (window.AudioContext || window.webkitAudioContext)();
      const t0 = ctxSom.currentTime;
      [[880, 0], [1320, .16]].forEach(([f, d]) => {
        const o = ctxSom.createOscillator(), g = ctxSom.createGain();
        o.type = "sine"; o.frequency.value = f;
        g.gain.setValueAtTime(0, t0 + d); g.gain.linearRampToValueAtTime(.18, t0 + d + .02); g.gain.exponentialRampToValueAtTime(.001, t0 + d + .5);
        o.connect(g).connect(ctxSom.destination); o.start(t0 + d); o.stop(t0 + d + .55);
      });
    } catch (_) {}
  }
  function notificar(titulo, corpo) {
    try { if ("Notification" in window && Notification.permission === "granted") new Notification(titulo, { body: corpo, icon: ATOMO_SVG, tag: titulo + corpo }); } catch (_) {}
  }
  function avisarHub(texto) { if (embutido) try { parent.postMessage({ hub: "aviso", texto }, "*"); } catch (_) {} }

  /* ══════ WIDGETS — GRADE (mover + redimensionar, com encaixe) ══════
     const g = new Aurora.Grade(areaEl, { colunas:12, linha:44, espaco:14, aoMudar(layout){} })
     g.adicionar({ id, x, y, w, h, minW, minH, el })   // el precisa ter .wg-cab e .wg-redim
     g.remover(id) · g.layout() · g.aplicar() · g.max(id)                                    */
  class Grade {
    constructor(area, { colunas = 12, linha = 44, espaco = 14, limiteUma = 760, aoMudar, travado = false, folga = 2 } = {}) {
      Object.assign(this, { area, colunas, linha, espaco, limiteUma, aoMudar, travado, folga, itens: [] });
      area.classList.add("wg-area");
      this.sombra = document.createElement("div");
      this.sombra.className = "wg-sombra";
      area.appendChild(this.sombra);
      new ResizeObserver(() => this.aplicar()).observe(area);
    }
    medir() {
      const W = this.area.clientWidth;
      this.uma = W < this.limiteUma;
      this.area.classList.toggle("uma", this.uma);
      this.ux = (W + this.espaco) / this.colunas;
      this.uy = this.linha + this.espaco;
    }
    geo(it) {
      return { left: it.x * this.ux, top: it.y * this.uy, width: it.w * this.ux - this.espaco, height: it.h * this.uy - this.espaco };
    }
    colide(a, b) { return a !== b && a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + b.h && a.y + a.h > b.y; }
    resolver(fixo) {
      const outros = this.itens.filter((i) => i !== fixo).sort((a, b) => a.y - b.y || a.x - b.x);
      const postos = fixo ? [fixo] : [];
      for (const it of outros) {
        let mexeu = true;
        while (mexeu) { mexeu = false; for (const p of postos) if (this.colide(it, p)) { it.y = p.y + p.h; mexeu = true; } }
        postos.push(it);
      }
      for (const it of [...this.itens].sort((a, b) => a.y - b.y || a.x - b.x)) {
        if (it === fixo) continue;
        while (it.y > 0) { it.y--; if (this.itens.some((o) => this.colide(it, o))) { it.y++; break; } }
      }
    }
    aplicar(exceto) {
      this.medir();
      let alturaUma = 0, fundoMax = 0;
      const ord = [...this.itens].sort((a, b) => a.y - b.y || a.x - b.x);
      for (const it of ord) {
        if (it.el.classList.contains("max")) continue;
        let g = this.geo(it);
        if (this.uma) { g = { left: 0, top: alturaUma, width: this.area.clientWidth, height: (it.hUma || Math.max(it.h, it.minH || 3)) * this.uy - this.espaco }; alturaUma += g.height + this.espaco; }
        fundoMax = Math.max(fundoMax, g.top + g.height);
        if (it === exceto) continue;
        it.el.style.transform = `translate(${g.left}px,${g.top}px)`;
        it.el.style.width = g.width + "px";
        it.el.style.height = g.height + "px";
      }
      this.area.style.height = (fundoMax + this.espaco + (this.uma ? 0 : this.uy * this.folga)) + "px";
    }
    mostrarSombra(it) {
      const g = this.geo(it);
      Object.assign(this.sombra.style, { transform: `translate(${g.left}px,${g.top}px)`, width: g.width + "px", height: g.height + "px" });
      this.sombra.classList.add("on");
    }
    layout() { return this.itens.map(({ id, x, y, w, h }) => ({ id, x, y, w, h })); }
    travar(sim) { this.travado = !!sim; this.area.classList.toggle("travada", this.travado); }
    salvar() { this.aoMudar && this.aoMudar(this.layout()); }
    adicionar(def) {
      const it = { minW: 2, minH: 3, ...def };
      it.w = Math.min(Math.max(it.w, it.minW), this.colunas);
      it.x = Math.min(Math.max(0, it.x ?? 0), this.colunas - it.w);
      if (it.y == null) it.y = this.itens.reduce((m, o) => Math.max(m, o.y + o.h), 0);
      this.itens.push(it);
      this.area.appendChild(it.el);
      this.ligar(it);
      this.resolver(it);
      this.aplicar();
      return it;
    }
    remover(id) {
      const i = this.itens.findIndex((x) => x.id === id);
      if (i < 0) return;
      const [it] = this.itens.splice(i, 1);
      it.el.style.opacity = "0";
      setTimeout(() => it.el.remove(), 250);
      this.resolver(null); this.aplicar(); this.salvar();
    }
    max(id) {
      const it = this.itens.find((x) => x.id === id);
      if (!it) return;
      const on = !it.el.classList.contains("max");
      it.el.classList.toggle("max", on);
      document.body.style.overflow = on ? "hidden" : "";
      if (!on) this.aplicar();
      return on;
    }
    ligar(it) {
      const cab = it.el.querySelector(".wg-cab"), redim = it.el.querySelector(".wg-redim");
      const inicio = (e, modo) => {
        if (this.travado || this.uma || it.el.classList.contains("max") || e.button > 0) return;
        if (modo === "mover" && e.target.closest("button,input,select,textarea,a,label")) return;
        e.preventDefault();
        const g = this.geo(it), base = this.itens.map((o) => ({ o, x: o.x, y: o.y }));
        const s = { px: e.clientX, py: e.clientY, g, w: it.w, h: it.h };
        const alvo = e.currentTarget;
        alvo.setPointerCapture(e.pointerId);
        it.el.classList.add(modo === "mover" ? "arrastando" : "redimensionando");
        this.mostrarSombra(it);
        let quadro = 0, ultimo = null;
        const mover = (ev) => { ultimo = ev; cancelAnimationFrame(quadro); quadro = requestAnimationFrame(processar); };
        const processar = () => {
          {
            if (!ultimo) return;
            const ev = ultimo; ultimo = null;
            const dx = ev.clientX - s.px, dy = ev.clientY - s.py;
            let nx = it.x, ny = it.y, nw = it.w, nh = it.h;
            if (modo === "mover") {
              it.el.style.transform = `translate(${s.g.left + dx}px,${s.g.top + dy}px)`;
              nx = Math.min(Math.max(0, Math.round((s.g.left + dx) / this.ux)), this.colunas - it.w);
              ny = Math.max(0, Math.round((s.g.top + dy) / this.uy));
            } else {
              const largura = Math.max(120, s.g.width + dx), altura = Math.max(100, s.g.height + dy);
              it.el.style.width = largura + "px"; it.el.style.height = altura + "px";
              nw = Math.min(Math.max(it.minW, Math.round((largura + this.espaco) / this.ux)), this.colunas - it.x);
              nh = Math.max(it.minH, Math.round((altura + this.espaco) / this.uy));
            }
            if (nx !== it.x || ny !== it.y || nw !== it.w || nh !== it.h) {
              base.forEach((b) => { if (b.o !== it) { b.o.x = b.x; b.o.y = b.y; } });
              Object.assign(it, { x: nx, y: ny, w: nw, h: nh });
              this.resolver(it);
              this.aplicar(it);
              this.mostrarSombra(it);
            }
          }
        };
        const fim = () => {
          cancelAnimationFrame(quadro);
          processar();
          alvo.removeEventListener("pointermove", mover);
          alvo.removeEventListener("pointerup", fim);
          alvo.removeEventListener("pointercancel", fim);
          it.el.classList.remove("arrastando", "redimensionando");
          this.sombra.classList.remove("on");
          this.resolver(null);
          this.aplicar();
          this.salvar();
          it.el.dispatchEvent(new CustomEvent("wg-mudou", { bubbles: true }));
        };
        alvo.addEventListener("pointermove", mover);
        alvo.addEventListener("pointerup", fim);
        alvo.addEventListener("pointercancel", fim);
      };
      cab && cab.addEventListener("pointerdown", (e) => inicio(e, "mover"));
      redim && redim.addEventListener("pointerdown", (e) => inicio(e, "redim"));
    }
  }

  const modalAberto = () => pilhaModais.length > 0;

  /* ══════ PERMISSÕES DO USUÁRIO NO MÓDULO ══════
     const P = await Aurora.permissoes.carregar("lila")
     P.pode("excluir") · P.nivel("titulo") → "editar" | "ver" | "oculto"
     P.nivelCampo("titulo") → "excluir" | "editar" | "ver" | "oculto" · P.aba("membros") / P.podeNaAba("membros", "editar")
     Administrador: "Modo permissões" (Configurações) mostra um escudo em cada
     elemento com data-perm="campo:xxx" | "acao:yyy" — clique para liberar ou
     bloquear aquele ponto para cada usuário.                                */
  const MODO_CHAVE = "wd.modoPerm";
  const iniciais = (n) => String(n || "?").trim().split(/\s+/).filter(Boolean).map((x) => x[0]).slice(0, 2).join("").toUpperCase() || "?";
  const permissoes = {
    estado: null, modulo: "",
    async carregar(modulo) {
      this.modulo = modulo;
      try { this.estado = await api("/api/eu?modulo=" + encodeURIComponent(modulo)); }
      catch (e) {
        if (e.status === 401) { const w = window.top || window; w.location.href = "/login?volta=" + encodeURIComponent(w.location.pathname + w.location.hash); }
        throw e;
      }
      temaDaConta(this.estado.preferencias);
      if (this.admin) {
        this._modo(localStorage.getItem(MODO_CHAVE) === "1");
        addEventListener("storage", (e) => { if (e.key === MODO_CHAVE) this._modo(e.newValue === "1"); });
      }
      return this.estado;
    },
    get usuario() { return this.estado?.usuario || null; },
    get admin() { return !!this.estado?.usuario?.admin; },
    pode(a) { return !!this.estado?.perm?.acoes?.[a]; },
    nivel(c) { return this.estado?.perm?.campos?.[c] || "editar"; },
    // GOVERNANÇA: nível completo do campo (oculto|ver|editar|excluir) e da aba (nenhum|ver|incluir|editar|excluir)
    nivelCampo(c) { return this.estado?.perm?.campos_nivel?.[c] || "excluir"; },
    aba(a) { return this.estado?.perm?.abas?.[a] || "excluir"; },
    podeNaAba(a, nivel) { const o = ["nenhum", "ver", "incluir", "editar", "excluir"]; return o.indexOf(this.aba(a)) >= o.indexOf(nivel); },
    _modo(on) {
      document.body.classList.toggle("modo-permissoes", on);
      clearInterval(this._iv);
      this._camada?.remove(); this._faixa?.remove(); this._camada = null;
      if (!on) return;
      this._camada = document.createElement("div"); this._camada.className = "perm-camada";
      this._faixa = document.createElement("div"); this._faixa.className = "perm-faixa";
      this._faixa.innerHTML = `${svg("escudo")} Modo permissões — clique num escudo para liberar ou bloquear <button type="button">Sair</button>`;
      this._faixa.querySelector("button").onclick = () => { try { localStorage.setItem(MODO_CHAVE, "0"); } catch (_) {} this._modo(false); };
      document.body.append(this._camada, this._faixa);
      const botoes = new Map();
      const tick = () => {
        if (!this._camada) return;
        const topo = pilhaModais[pilhaModais.length - 1], vistos = new Set();
        document.querySelectorAll("[data-perm]").forEach((el) => {
          if (topo && !topo.contains(el)) return;
          const r = el.getBoundingClientRect();
          if (r.width < 2 || r.height < 2 || r.bottom < 0 || r.top > innerHeight) return;
          let b = botoes.get(el);
          if (!b) {
            const [tipo] = el.dataset.perm.split(":");
            b = document.createElement("button"); b.type = "button"; b.className = "perm-escudo" + (tipo === "acao" ? " acao" : "");
            b.innerHTML = svg(tipo === "acao" ? "raio" : "escudo");
            b.onclick = (ev) => { ev.stopPropagation(); this.editar(el.dataset.perm); };
            this._camada.appendChild(b); botoes.set(el, b);
          }
          const [tipo, k] = el.dataset.perm.split(":"), esq = this.estado.esquema || {};
          b.title = (tipo === "acao" ? "Ação: " : "Campo: ") + (((tipo === "acao" ? esq.acoes : esq.campos) || {})[k] || k);
          b.style.left = Math.min(innerWidth - 28, Math.max(4, r.right - 14)) + "px";
          b.style.top = Math.max(4, r.top - 10) + "px";
          vistos.add(el);
        });
        botoes.forEach((b, el) => { if (!vistos.has(el)) { b.remove(); botoes.delete(el); } });
      };
      tick(); this._iv = setInterval(tick, 200);
    },
    async editar(chave) {
      const [tipo, k] = chave.split(":"), esq = this.estado.esquema || {};
      const rot = ((tipo === "acao" ? esq.acoes : esq.campos) || {})[k] || k;
      let lista;
      try { lista = (await api("/api/admin/usuarios")).usuarios.filter((u) => !u.admin); }
      catch (e) { toast("Não consegui carregar os usuários: " + esc(e.message), [], { cor: "var(--rosa)" }); return; }
      if (!lista.length) { toast("Ainda não há usuários (além de administradores). Crie em ⚙ Configurações → Usuários.", [], { cor: "var(--violeta)", duracao: 7000 }); return; }
      const mod = this.modulo;
      const perm = (u) => (u.modulos || {})[mod] || {};
      const opcoes = tipo === "acao" ? [["1", "Permitir", "#34d399"], ["0", "Negar", "#fb7185"]] : [["excluir", "Excluir", "#f59e0b"], ["editar", "Editar", "#34d399"], ["ver", "Só ver", "#60a5fa"], ["oculto", "Oculto", "#fb7185"]];
      const escolha = {};
      lista.forEach((u) => { escolha[u.login] = tipo === "acao" ? ((perm(u).acoes || {})[k] ? "1" : "0") : (((v) => (!v || (v === "editar" && !perm(u).gov) ? "excluir" : v))((perm(u).campos || {})[k])); });
      const seg = (login) => `<div class="seg" data-u="${esc(login)}">${opcoes.map(([v, r, c]) => `<button type="button" data-v="${v}" style="--c:${c}" class="${escolha[login] === v ? "ativo" : ""}">${r}</button>`).join("")}</div>`;
      modal({
        titulo: (tipo === "acao" ? "Ação · " : "Campo · ") + rot, icone: tipo === "acao" ? "raio" : "escudo", largura: 640,
        html: `<p style="margin:0 0 14px;color:var(--txt2);font-size:.84rem;line-height:1.6">${tipo === "acao" ? `Quem pode <b>${esc(rot)}</b>` : `O que cada pessoa pode fazer com o campo <b>${esc(rot)}</b>`} neste módulo.
            Vale a partir do próximo carregamento da pessoa e é conferido no servidor.</p>
          <div style="display:flex;align-items:center;gap:8px;margin-bottom:12px;font-size:.75rem;color:var(--txt3)">Todos:
            ${opcoes.map(([v, r, c]) => `<button type="button" class="chip" data-todos="${v}" style="--c:${c}">${r}</button>`).join("")}</div>
          ${lista.map((u) => `<div class="perm-linha"><span class="av">${iniciais(u.nome)}</span><div><b>${esc(u.nome)}</b><small>@${esc(u.login)}${k !== "acessar" && !(perm(u).acoes || {}).acessar ? " · ainda sem acesso ao módulo" : ""}${u.ativo ? "" : " · inativo"}</small></div>${seg(u.login)}</div>`).join("")}`,
        botoes: [{ rotulo: "Cancelar" }, { rotulo: "Salvar", classe: "btn", icone: "check", principal: true, acao: async () => {
          const valores = {};
          Object.entries(escolha).forEach(([l, v]) => { valores[l] = tipo === "acao" ? v === "1" : v; });
          try { await api("/api/admin/permissao", { method: "PUT", body: { modulo: mod, tipo, chave: k, valores } }); toast(`✓ <b>${esc(rot)}</b> atualizado para ${lista.length} usuário(s).`, [], { cor: "var(--verde)" }); }
          catch (e) { toast("Não salvou: " + esc(e.message), [], { cor: "var(--rosa)" }); return false; }
        } }],
        aoAbrir(cx) {
          cx.addEventListener("click", (ev) => {
            const b = ev.target.closest(".seg[data-u] button");
            if (b) { escolha[b.parentElement.dataset.u] = b.dataset.v; b.parentElement.querySelectorAll("button").forEach((x) => x.classList.toggle("ativo", x === b)); }
            const t = ev.target.closest("[data-todos]");
            if (t) { Object.keys(escolha).forEach((l) => (escolha[l] = t.dataset.todos)); cx.querySelectorAll(".seg[data-u] button").forEach((x) => x.classList.toggle("ativo", x.dataset.v === t.dataset.todos)); }
          });
        },
      });
    },
  };
  /* ═══ MODO MOBILE: ligado no hub (botão 📱). O cabeçalho do módulo vira um popup que sobe da setinha de baixo ═══ */
  if (window.top !== window) {
    const MM = "hub.modoMobile", h = document.documentElement;
    let cab = null, seta = null;
    const fechar = () => h.classList.remove("hub-mm-aberto");
    const montar = () => {
      cab = cab || document.querySelector("header.topo, #wNav");
      if (!cab) return false;
      cab.classList.add("hub-mm-cab");
      if (!seta) {
        seta = document.createElement("button");
        seta.type = "button"; seta.className = "hub-mm-seta"; seta.title = "Mostrar o menu do módulo"; seta.setAttribute("aria-label", "Mostrar o menu do módulo");
        seta.innerHTML = '<svg viewBox="0 0 24 24"><path d="M6 15l6-6 6 6"/></svg>';
        seta.onclick = () => h.classList.add("hub-mm-aberto");
        const veu = document.createElement("div"); veu.className = "hub-mm-veu"; veu.onclick = fechar;
        /* o véu fica JUNTO do cabeçalho (mesma camada): se fosse para o fim da página, ficava por cima do
           menu e "engolia" o toque nas seções */
        cab.before(veu); document.body.append(seta);
        cab.addEventListener("click", (e) => { if (e.target.closest("nav button, nav a, .lado button, .nav button, .w-abas button, [data-sec], [data-aba]")) setTimeout(fechar, 150); }, true);
      }
      return true;
    };
    const aplicar = () => {
      let on = false; try { on = localStorage.getItem(MM) === "1"; } catch (_) {}
      if (on && !montar()) on = false;
      h.classList.toggle("hub-mm", on); if (!on) fechar();
    };
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", aplicar); else aplicar();
    addEventListener("storage", (e) => { if (e.key === MM) aplicar(); });
    addEventListener("message", (e) => { if (e.origin === location.origin && e.data && e.data.hub === "mm") aplicar(); });
    addEventListener("keydown", (e) => { if (e.key === "Escape") fechar(); });
  }
  window.Aurora = { embutido, esc, api, tema, permissoes, iniciais, ICONES, svg, orbe, atomo, ATOMO_SVG, marca, fundo, modal, modalAberto, confirmar, toast, som, notificar, avisarHub, Grade };
})();
