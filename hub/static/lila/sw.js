/* sw.js — deixa o hub instalável como app (celular e computador).
   Não guarda tela nem dado de ninguém: só o ícone, para mostrar um aviso
   quando abrir sem sinal. Servido em /lila/sw.js (só o app da Lila). */
const CACHE = "lila-app-v1";
self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(["/lila/app/icone-192.png"])).then(() => self.skipWaiting()));
});
self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k.startsWith("lila-app") && k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener("fetch", e => {
  const u = new URL(e.request.url);
  if (e.request.method !== "GET" || u.origin !== location.origin || e.request.mode !== "navigate") return;
  e.respondWith(fetch(e.request).catch(() => new Response(
    '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">' +
    '<body style="margin:0;min-height:100vh;display:grid;place-items:center;background:#fff;color:#111;font:15px Inter,system-ui,sans-serif;text-align:center;padding:24px">' +
    '<div><img src="/lila/app/icone-192.png" width="96" height="96" style="border-radius:24px"><h2 style="font-weight:600;margin:16px 0 6px">Sem conexão</h2>' +
    '<p style="color:#737373">Confira o sinal e tente de novo.</p><button onclick="location.reload()" style="margin-top:10px;padding:10px 18px;border-radius:12px;border:0;background:#0095f6;color:#fff;font:inherit">Tentar de novo</button></div>',
    { headers: { "Content-Type": "text/html; charset=utf-8" } })));
});
