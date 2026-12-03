"""
hub/lila_vitrine.py — Lila Closet: vitrine da bio (plano B) + webhook do Instagram (plano A).

PLANO B — link da bio, sem depender da Meta:
    /lila/                                 página pública com cara de perfil do Instagram
    GET  /api/lila-publico/vitrine         perfil + modelos do catálogo
    GET  /api/lila-publico/foto/{fid}      foto do catálogo (só catálogo é pública)
    GET  /api/lila-publico/logo            logo da Lila
    POST /api/lila-publico/pedido          vira PROSPECT (origem "bio", com o desconto da bio)

PLANO A — Instagram Direct (API oficial da Meta), liga sozinho quando o Render tiver:
    IG_VERIFY_TOKEN   texto qualquer, o mesmo digitado no painel da Meta
    IG_APP_SECRET     "Chave secreta do app" (confere a assinatura de cada aviso)
    IG_ACCESS_TOKEN   token da conta do Instagram (para buscar o @ e responder)
    GET/POST /api/lila-publico/instagram/webhook    a Meta chama aqui
    DM recebida → prospect (origem "instagram") com a conversa; 1ª mensagem recebe a
    resposta automática (Ajustes do Prospects) com o link da bio.

Gestão (com login, aba Prospects):
    /api/atelier/catalogo…, /api/atelier/fotos/{fid}, /api/atelier/prospects/{pid} (PUT),
    /api/atelier/prospects/{pid}/responder, /api/atelier/instagram/status

Fotos ficam na coleção lila_fotos (fora do cache do atelier, para o /estado não pesar).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse, Response

import atelier
import banco

log = logging.getLogger("lila_vitrine")
router = APIRouter()
PASTA = Path(__file__).parent / "static" / "lila"
LOGO = Path(__file__).parent / "recursos" / "lila.png"
COL_FOTOS = "lila_fotos"
COL_EVENTOS = "lila_instagram_eventos"
GRAPH = "https://graph.instagram.com/v21.0"
MAX_FOTO = 900_000
ETAPAS = ("novo", "conversa", "orcamento", "ganho", "perdido")

CFG_PADRAO = {"desconto_bio_pct": "10", "instagram_usuario": "lilaclosetatelier", "whatsapp": "",
              "bio_texto": "Vestidos sob medida ✂️ Festa · Noiva · Debutante\nEncomende pelo link e ganhe desconto 💛",
              "resposta_auto": "Oi! 💛 Recebemos sua mensagem. Para escolher o modelo e garantir o desconto, faça seu pedido por aqui: {link}"}


def ig_usuario() -> str:
    """@ do Instagram da Lila — aceita "lila", "@lila" ou o link inteiro (instagram.com/lila?...)."""
    v = _cfg("instagram_usuario").strip()
    m = re.search(r"instagram\.com/([A-Za-z0-9._]+)", v)
    v = (m.group(1) if m else v).lstrip("@").split("?")[0].strip("/ ")
    return v if re.fullmatch(r"[A-Za-z0-9._]{1,30}", v) else CFG_PADRAO["instagram_usuario"]


def _cfg(k: str) -> str:
    v = (atelier.BASE.cfg or {}).get(k)
    return str(v if v not in (None, "") else CFG_PADRAO.get(k, ""))


def _agora_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _base_pronta():
    if not banco.configurado():
        raise HTTPException(503, "Sistema em manutenção. Tente mais tarde.")
    if not atelier.BASE.d:
        atelier.BASE.carregar()


# ══════════════════════════════════════════════════════════════════════════════
# Fotos (lila_fotos): {tipo: catalogo|prospect, mime, b64, criado_em}
# ══════════════════════════════════════════════════════════════════════════════
_cache_fotos: dict[str, tuple[float, dict]] = {}
_trava_fotos = threading.Lock()


def _ler_data_uri(uri: str) -> tuple[str, bytes]:
    m = re.fullmatch(r"data:(image/(?:jpeg|png|webp));base64,([A-Za-z0-9+/=]+)", uri or "")
    if not m:
        raise HTTPException(422, "Imagem inválida (use JPG ou PNG).")
    if len(uri) > MAX_FOTO:
        raise HTTPException(413, "Imagem grande demais — use uma foto menor.")
    return m.group(1), base64.b64decode(m.group(2))


def salvar_foto(tipo: str, mime: str, dados: bytes) -> str:
    ref = banco.db_lila().collection(COL_FOTOS).document()
    ref.set({"tipo": tipo, "mime": mime, "b64": base64.b64encode(dados).decode(), "criado_em": _agora_iso()}, timeout=banco.TIMEOUT)
    return ref.id


def _foto(fid: str) -> dict | None:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", fid or ""):
        return None
    with _trava_fotos:
        c = _cache_fotos.get(fid)
        if c and time.time() - c[0] < 3600:
            return c[1]
    doc = banco.db_lila().collection(COL_FOTOS).document(fid).get(timeout=banco.TIMEOUT)
    d = doc.to_dict() if doc.exists else None
    with _trava_fotos:
        if len(_cache_fotos) > 200:
            _cache_fotos.clear()
        _cache_fotos[fid] = (time.time(), d)
    return d


def apagar_foto(fid: str | None):
    if fid:
        banco.db_lila().collection(COL_FOTOS).document(fid).delete(timeout=banco.TIMEOUT)
        with _trava_fotos:
            _cache_fotos.pop(fid, None)


def _resposta_foto(d: dict | None, publico: bool) -> Response:
    if not d or (publico and d.get("tipo") != "catalogo"):
        raise HTTPException(404, "Foto não encontrada.")
    return Response(base64.b64decode(d["b64"]), media_type=d.get("mime") or "image/jpeg",
                    headers={"Cache-Control": "public, max-age=86400" if publico else "private, max-age=86400"})


def _encolher(dados: bytes, lado=1280) -> tuple[str, bytes]:
    """Foto que vem do Instagram: reduz para caber no banco."""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(dados)).convert("RGB")
        im.thumbnail((lado, lado))
        for q in (82, 72, 62):
            b = io.BytesIO()
            im.save(b, "JPEG", quality=q, optimize=True)
            if b.tell() * 4 / 3 < MAX_FOTO - 100:
                return "image/jpeg", b.getvalue()
    except Exception:
        log.exception("não consegui reduzir a foto")
    raise ValueError("foto grande demais")


# ══════════════════════════════════════════════════════════════════════════════
# PLANO B — página pública da bio
# ══════════════════════════════════════════════════════════════════════════════
@router.get("/lila", include_in_schema=False)
def _sem_barra():
    return RedirectResponse("/lila/", status_code=307)


@router.get("/lila/", include_in_schema=False)
def pagina():
    return FileResponse(PASTA / "index.html", media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})


@router.get("/lila/privacidade", include_in_schema=False)
def privacidade():
    return FileResponse(PASTA / "privacidade.html", media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})


@router.get("/lila/manifest.webmanifest", include_in_schema=False)
def manifesto():
    return FileResponse(PASTA / "manifest.webmanifest", media_type="application/manifest+json", headers={"Cache-Control": "no-cache"})


@router.get("/lila/sw.js", include_in_schema=False)
def service_worker():
    return FileResponse(PASTA / "sw.js", media_type="application/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/lila/"})


@router.get("/lila/app/{nome}", include_in_schema=False)
def icone_app(nome: str):
    if nome not in ("icone-180.png", "icone-192.png", "icone-512.png", "icone-m-180.png", "icone-m-192.png", "icone-m-512.png"):
        raise HTTPException(404, "Arquivo não encontrado.")
    return FileResponse(PASTA / "app" / nome, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@router.get("/api/lila-publico/logo", include_in_schema=False)
def logo():
    return FileResponse(LOGO, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@router.get("/api/lila-publico/foto/{fid}")
def foto_publica(fid: str):
    if not banco.configurado():
        raise HTTPException(404, "Foto não encontrada.")
    return _resposta_foto(_foto(fid), publico=True)


def modelos(so_ativos=True) -> list[dict]:
    l = [m for m in atelier.BASE.lista("catalogo") if not so_ativos or m.get("ativo", True)]
    l.sort(key=lambda m: (int(m.get("ordem") or 0), str(m.get("criado_em") or "")), reverse=False)
    return [{"id": m["id"], "titulo": m.get("titulo") or "Modelo", "descricao": m.get("descricao") or "",
             "preco": m.get("preco") or 0, "ativo": bool(m.get("ativo", True)), "ordem": int(m.get("ordem") or 0),
             "foto": f"/api/lila-publico/foto/{m['foto_id']}" if m.get("foto_id") else ""} for m in l]


@router.get("/api/lila-publico/vitrine")
def vitrine():
    _base_pronta()
    try:
        desc = max(0, min(90, int(float(_cfg("desconto_bio_pct") or 0))))
    except ValueError:
        desc = 0
    zap = re.sub(r"\D", "", _cfg("whatsapp") or atelier.BASE.cfg.get("telefone") or "")
    if zap and not zap.startswith("55"):
        zap = "55" + zap
    import lila_ajustes as AJ
    c = AJ.cfg()
    b = c["bio"]
    ms = modelos()
    if not b["mostrar_precos"]:
        ms = [{**m, "preco": 0} for m in ms]
    return {"perfil": {"nome": "Lila Closet", "usuario": ig_usuario(), "bio": _cfg("bio_texto"),
                       "desconto_pct": b["desconto_pct"] if b["mostrar_desconto"] else 0, "whatsapp": zap if b["mostrar_whatsapp"] else "",
                       "local": atelier.BASE.cfg.get("endereco", "")},
            "modelos": ms,
            "opcoes": {"aceitar_foto": b["aceitar_foto"], "pedir_instagram": b["pedir_instagram"], "pedir_data_evento": b["pedir_data_evento"],
                       "pedir_mensagem": b["pedir_mensagem"], "banner_app": b["mostrar_banner_app"], "como_funciona": b["como_funciona"] if b["mostrar_como_funciona"] else "",
                       "texto_confirmacao": b["texto_confirmacao"], "cupom": c["cupons"]["ativo"] and any(x["ativo"] for x in c["cupons"]["lista"]),
                       "app": c["app"]["ativo"], "chat": c["app"]["ativo"] and c["app"]["chat"], "acesso": c["app"]["acesso"],
                       "horario": {"mostrar": c["horario"]["ativo"] and c["horario"]["mostrar_status"], "aberto": AJ.aberto_agora(c), "texto": AJ.texto_horario(c)},
                       "acompanhamento": c["acompanhamento"]["ativo"]}}


_envios: dict[str, list[float]] = {}
_trava_envios = threading.Lock()


def _limitar(request: Request, maximo=6, janela=900):
    ip = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip() or (request.client.host if request.client else "?")
    agora = time.time()
    with _trava_envios:
        l = [t for t in _envios.get(ip, []) if agora - t < janela]
        if len(l) >= maximo:
            raise HTTPException(429, "Muitos pedidos seguidos. Aguarde alguns minutos.")
        l.append(agora)
        _envios[ip] = l
        if len(_envios) > 5000:
            _envios.clear()


def _t(v, n) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()[:n]


@router.post("/api/lila-publico/pedido")
async def pedido_bio(request: Request):
    _base_pronta()
    try:
        c = await request.json()
    except Exception:
        raise HTTPException(400, "Envio inválido.")
    nome, zap = _t(c.get("nome"), 80), re.sub(r"\D", "", str(c.get("whatsapp") or ""))[:15]
    if len(nome) < 3:
        raise HTTPException(422, "Escreva seu nome.")
    if len(zap) < 10:
        raise HTTPException(422, "Informe seu WhatsApp com DDD.")
    modelo = None
    if c.get("modelo_id"):
        modelo = atelier.BASE.get("catalogo", str(c["modelo_id"]))
    import lila_ajustes as AJ
    AC = AJ.cfg()
    if c.get("foto") and not AC["bio"]["aceitar_foto"]:
        c["foto"] = None
    if not modelo and not c.get("foto"):
        raise HTTPException(422, "Escolha um modelo da grade." if not AC["bio"]["aceitar_foto"] else "Escolha um modelo ou envie a foto do modelo que você quer.")
    cup = AJ.cupom(str(c.get("cupom") or "")) if c.get("cupom") else None
    if c.get("cupom") and not cup:
        raise HTTPException(422, "Cupom inválido ou vencido.")
    _limitar(request)
    foto_id = None
    if c.get("foto"):
        mime, dados = _ler_data_uri(str(c["foto"]))
        foto_id = salvar_foto("prospect", mime, dados)
    desc = AJ.desconto_final(AC["bio"]["desconto_pct"] if AC["bio"]["mostrar_desconto"] else 0, cup, AC)
    if cup:
        AJ.usar_cupom(cup["codigo"])
    data_ev = str(c.get("data_evento") or "")[:10]
    import lila_cliente as LC
    tel = LC.digitos(zap)
    ja = next((x for x in atelier.BASE.lista("prospects") if tel and LC.digitos(x.get("telefone")) == tel and x.get("codigo")), None)
    resumo = " · ".join(x for x in [f"Quero o modelo {modelo['titulo']}" if modelo else "Mandei a foto do modelo que eu quero",
                                     f"evento em {data_ev[8:10]}/{data_ev[5:7]}/{data_ev[:4]}" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", data_ev) else "",
                                     f"cupom {cup['codigo']}" if cup else "", _t(c.get("mensagem"), 800)] if x)
    msg = {"de": "cliente", "canal": "bio", "texto": resumo, "fotos_ids": [foto_id] if foto_id else [], "em": _agora_iso()}
    p = {"nome": nome, "telefone": zap, "instagram": _t(c.get("instagram"), 40).lstrip("@"), "origem": "bio",
         "etapa": "novo", "lido": False, "desconto_pct": desc, "data_evento": data_ev if re.fullmatch(r"\d{4}-\d{2}-\d{2}", data_ev) else "",
         "modelo_id": modelo["id"] if modelo else "", "modelo_titulo": (modelo or {}).get("titulo", ""),
         "modelo_preco": (modelo or {}).get("preco", 0), "foto_id": foto_id or "",
         "cupom": cup["codigo"] if cup else "", "obs": _t(c.get("mensagem"), 800), "mensagens": [msg], "criado_em": atelier.agora(), "_criado_em": atelier._now_iso(),
         "atualizado_em": _agora_iso(), "ultima_msg_em": msg["em"]}
    if ja:     # já é contato (pediu antes / já tem o app): junta na mesma conversa
        pid, cod = ja["id"], ja["codigo"]
        atelier.BASE.upd("prospects", pid, {"mensagens": (list(ja.get("mensagens") or []) + [msg])[-200:], "lido": False, "arquivada": False, "ultima_msg_em": msg["em"],
                                             "atualizado_em": msg["em"], "etapa": "novo" if ja.get("etapa") in ("perdido", "ganho") else ja.get("etapa") or "novo",
                                             **({k: p[k] for k in ("modelo_id", "modelo_titulo", "modelo_preco", "desconto_pct", "data_evento") if p.get(k)}),
                                             **({"foto_id": foto_id} if foto_id else {})})
    else:
        p["codigo"] = cod = LC.novo_codigo()
        pid = atelier.BASE.add("prospects", p)
    from fastapi.responses import JSONResponse
    resp = JSONResponse({"ok": True, "protocolo": pid[:6].upper(), "desconto_pct": desc, "primeiro_nome": nome.split(" ")[0], "codigo": cod})
    LC.abrir_sessao(resp, request, pid, cod)      # já entra na "Minha área"
    return resp


# ══════════════════════════════════════════════════════════════════════════════
# PLANO A — webhook do Instagram (Meta)
# ══════════════════════════════════════════════════════════════════════════════
def _env(k: str) -> str:
    return (os.environ.get(k) or "").strip()


_status = {"ultimo_evento": None, "ultimo_erro": None, "eventos": 0}


@router.get("/api/lila-publico/instagram/webhook")
def webhook_verificar(request: Request):
    q = request.query_params
    tok = _env("IG_VERIFY_TOKEN")
    if tok and q.get("hub.mode") == "subscribe" and hmac.compare_digest(q.get("hub.verify_token") or "", tok):
        return PlainTextResponse(q.get("hub.challenge") or "")
    raise HTTPException(403, "Token de verificação não confere.")


def assinatura_ok(corpo: bytes, cabecalho: str, segredo: str) -> bool:
    if not segredo or not cabecalho.startswith("sha256="):
        return False
    esperado = hmac.new(segredo.encode(), corpo, hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperado, cabecalho[7:])


def extrair_mensagens(payload: dict) -> list[dict]:
    """Lê o aviso da Meta (Instagram Login ou Messenger API) → [{de, para, texto, fotos, mid, em}]. Ignora eco (o que a Lila mandou)."""
    out = []
    for ent in payload.get("entry") or []:
        for ev in (ent.get("messaging") or []):
            msg = ev.get("message") or {}
            if not msg or msg.get("is_echo") or msg.get("is_deleted"):
                continue
            fotos = [((a.get("payload") or {}).get("url")) for a in (msg.get("attachments") or [])
                     if a.get("type") in ("image", "share", "story_mention", "ig_reel", "reel") and (a.get("payload") or {}).get("url")]
            out.append({"de": str((ev.get("sender") or {}).get("id") or ""), "para": str((ev.get("recipient") or {}).get("id") or ""),
                        "texto": str(msg.get("text") or "")[:2000], "fotos": fotos[:4], "mid": str(msg.get("mid") or ""),
                        "em": datetime.fromtimestamp((ev.get("timestamp") or time.time() * 1000) / 1000, timezone.utc).isoformat()})
    return [m for m in out if m["de"]]


def _graph(metodo: str, caminho: str, **kw):
    import httpx
    tok = _env("IG_ACCESS_TOKEN")
    if not tok:
        return None
    with httpx.Client(timeout=15) as c:
        r = c.request(metodo, f"{GRAPH}{caminho}", params={"access_token": tok, **kw.pop("params", {})}, **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"Instagram {r.status_code}: {r.text[:200]}")
    return r.json()


def enviar_dm(igsid: str, texto: str):
    return _graph("POST", "/me/messages", json={"recipient": {"id": igsid}, "message": {"text": texto[:1000]}})


def link_bio(request: Request | None = None) -> str:
    base = _env("HUB_URL_PUBLICA") or (str(request.base_url).rstrip("/") if request else "https://wendleyservice.onrender.com")
    return base.replace("http://", "https://") + "/lila/"


def registrar_mensagem(m: dict, link: str) -> tuple[str, bool]:
    """Junta a mensagem no prospect daquela pessoa (cria se for a primeira). Devolve (id, é_novo)."""
    _base_pronta()
    p = next((x for x in atelier.BASE.lista("prospects") if str(x.get("ig_id") or "") == m["de"]), None)
    item = {"de": "cliente", "canal": "instagram", "texto": m["texto"], "fotos": m["fotos"], "em": m["em"], "mid": m["mid"]}
    if p:
        hist = (list(p.get("mensagens") or []) + [item])[-200:]
        atelier.BASE.upd("prospects", p["id"], {"mensagens": hist, "lido": False, "arquivada": False, "ultima_msg_em": m["em"], "atualizado_em": _agora_iso(),
                                                 "etapa": "conversa" if p.get("etapa") in (None, "", "perdido") else p.get("etapa")})
        return p["id"], False
    pid = atelier.BASE.add("prospects", {"nome": f"Instagram ···{m['de'][-4:]}", "telefone": "", "instagram": "", "ig_id": m["de"],
                                          "origem": "instagram", "etapa": "novo", "lido": False, "mensagens": [item], "obs": "",
                                          "ultima_msg_em": m["em"], "criado_em": atelier.agora(), "_criado_em": atelier._now_iso(),
                                          "atualizado_em": _agora_iso()})
    return pid, True


def _completar(pid: str, m: dict, novo: bool, link: str):
    """Fora da resposta à Meta: busca o @, guarda as fotos e manda a resposta automática."""
    mud = {}
    try:
        if novo and _env("IG_ACCESS_TOKEN"):
            u = _graph("GET", f"/{m['de']}", params={"fields": "name,username"}) or {}
            if u.get("username"):
                mud.update(instagram=u["username"], nome=u.get("name") or "@" + u["username"])
    except Exception as e:
        _status["ultimo_erro"] = str(e)[:200]
    fotos_ids = []
    for url in m["fotos"][:2]:
        try:
            import httpx
            r = httpx.get(url, timeout=20)
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
                mime, dados = _encolher(r.content)
                fotos_ids.append(salvar_foto("prospect", mime, dados))
        except Exception as e:
            _status["ultimo_erro"] = f"foto: {str(e)[:150]}"
    p = atelier.BASE.get("prospects", pid) or {}
    if fotos_ids:
        hist = list(p.get("mensagens") or [])
        for h in reversed(hist):
            if h.get("mid") == m["mid"]:
                h["fotos_ids"] = fotos_ids
                break
        mud["mensagens"] = hist
        if not p.get("foto_id"):
            mud["foto_id"] = fotos_ids[0]
    import lila_ajustes as AJ
    resp = _cfg("resposta_auto").replace("{link}", link) if AJ.cfg()["instagram"]["resposta_auto_ativo"] else ""
    if not novo and _env("IG_ACCESS_TOKEN"):       # robô: fora do horário / perguntas frequentes
        p2 = atelier.BASE.get("prospects", pid) or p
        for tipo, txt in AJ.respostas_robo(p2, m["texto"], "instagram"):
            if tipo == "boas_vindas":
                continue
            try:
                enviar_dm(m["de"], txt)
                mud["mensagens"] = (mud.get("mensagens") or list(p2.get("mensagens") or [])) + [{"de": "lila", "canal": "instagram", "texto": txt, "em": _agora_iso(), "auto": tipo}]
            except Exception as e:
                _status["ultimo_erro"] = str(e)[:200]
    if novo and resp.strip() and _env("IG_ACCESS_TOKEN"):
        try:
            enviar_dm(m["de"], resp)
            mud["mensagens"] = (mud.get("mensagens") or list(p.get("mensagens") or [])) + [{"de": "lila", "canal": "instagram", "texto": resp, "em": _agora_iso(), "auto": True}]
        except Exception as e:
            _status["ultimo_erro"] = str(e)[:200]
    if mud:
        atelier.BASE.upd("prospects", pid, mud)


@router.post("/api/lila-publico/instagram/webhook")
async def webhook_receber(request: Request, tarefas: BackgroundTasks):
    corpo = await request.body()
    segredo = _env("IG_APP_SECRET")
    if not segredo:
        raise HTTPException(503, "Instagram ainda não configurado.")
    if not assinatura_ok(corpo, request.headers.get("x-hub-signature-256", ""), segredo):
        raise HTTPException(403, "Assinatura inválida.")
    try:
        payload = json.loads(corpo or b"{}")
    except ValueError:
        raise HTTPException(400, "JSON inválido.")
    _status["eventos"] += 1
    _status["ultimo_evento"] = _agora_iso()
    link = link_bio(request)
    import lila_ajustes as AJ
    if not AJ.cfg()["instagram"]["receber_dm"]:
        return {"ok": True, "ignorado": True}
    for m in extrair_mensagens(payload):
        try:
            pid, novo = registrar_mensagem(m, link)
            tarefas.add_task(_completar, pid, m, novo, link)
        except Exception as e:
            log.exception("webhook instagram")
            _status["ultimo_erro"] = str(e)[:200]
    return {"ok": True}   # responder rápido: a Meta reenvia se demorar


# ══════════════════════════════════════════════════════════════════════════════
# Gestão (com login — aba Prospects)
# ══════════════════════════════════════════════════════════════════════════════
def _ctx(request: Request, texto="mexer em prospects"):
    return atelier._ctx(request, "pedidos", texto)


@router.get("/api/atelier/instagram/status")
def instagram_status(request: Request):
    _ctx(request, "ver o Instagram")
    return {"verify_token": bool(_env("IG_VERIFY_TOKEN")), "app_secret": bool(_env("IG_APP_SECRET")), "access_token": bool(_env("IG_ACCESS_TOKEN")),
            "webhook_url": link_bio(request).replace("/lila/", "/api/lila-publico/instagram/webhook"), "link_bio": link_bio(request), **_status}


@router.get("/api/atelier/fotos/{fid}")
def foto_privada(fid: str, request: Request):
    _ctx(request, "ver fotos")
    return _resposta_foto(_foto(fid), publico=False)


@router.get("/api/atelier/catalogo")
def catalogo_listar(request: Request):
    _ctx(request, "ver o catálogo")
    return {"modelos": modelos(so_ativos=False), "link": link_bio(request)}


def _preco(v) -> float:
    try:
        return round(max(float(str(v or 0).replace(",", ".")), 0.0), 2)
    except ValueError:
        raise HTTPException(422, "Preço inválido.")


@router.post("/api/atelier/catalogo")
async def catalogo_novo(request: Request):
    _ctx(request, "mexer no catálogo")
    c = await request.json()
    titulo = _t(c.get("titulo"), 80)
    if not titulo:
        raise HTTPException(422, "Dê um nome ao modelo.")
    mime, dados = _ler_data_uri(str(c.get("foto") or ""))
    fid = salvar_foto("catalogo", mime, dados)
    mid = atelier.BASE.add("catalogo", {"titulo": titulo, "descricao": _t(c.get("descricao"), 400), "preco": _preco(c.get("preco")),
                                        "foto_id": fid, "ativo": True, "ordem": int(c.get("ordem") or 0), "criado_em": _agora_iso()})
    return {"ok": True, "id": mid}


@router.put("/api/atelier/catalogo/{mid}")
async def catalogo_editar(mid: str, request: Request):
    _ctx(request, "mexer no catálogo")
    m = atelier.BASE.get("catalogo", mid)
    if not m:
        raise HTTPException(404, "Modelo não encontrado.")
    c = await request.json()
    mud = {}
    if "titulo" in c:
        mud["titulo"] = _t(c["titulo"], 80) or m.get("titulo")
    if "descricao" in c:
        mud["descricao"] = _t(c["descricao"], 400)
    if "preco" in c:
        mud["preco"] = _preco(c["preco"])
    if "ativo" in c:
        mud["ativo"] = bool(c["ativo"])
    if "ordem" in c:
        mud["ordem"] = int(c["ordem"] or 0)
    if c.get("foto"):
        mime, dados = _ler_data_uri(str(c["foto"]))
        mud["foto_id"] = salvar_foto("catalogo", mime, dados)
        apagar_foto(m.get("foto_id"))
    if mud:
        atelier.BASE.upd("catalogo", mid, mud)
    return {"ok": True}


@router.delete("/api/atelier/catalogo/{mid}")
def catalogo_apagar(mid: str, request: Request):
    _ctx(request, "mexer no catálogo")
    m = atelier.BASE.get("catalogo", mid)
    if m:
        apagar_foto(m.get("foto_id"))
        atelier.BASE.dele("catalogo", mid)
    return {"ok": True}


@router.put("/api/atelier/prospects/{pid}")
async def prospect_editar(pid: str, request: Request):
    _ctx(request, "editar prospects")
    p = atelier.BASE.get("prospects", pid)
    if not p:
        raise HTTPException(404, "Prospect não encontrado.")
    c = await request.json()
    mud = {}
    for k, n in (("nome", 120), ("telefone", 40), ("instagram", 40), ("obs", 800)):
        if k in c:
            mud[k] = _t(c[k], n).lstrip("@") if k == "instagram" else _t(c[k], n)
    if "etapa" in c:
        if c["etapa"] not in ETAPAS:
            raise HTTPException(422, "Etapa inválida.")
        mud["etapa"] = c["etapa"]
    if "lido" in c:
        mud["lido"] = bool(c["lido"])
    if "arquivada" in c:
        mud["arquivada"] = bool(c["arquivada"])
    if "data_evento" in c:
        d = str(c["data_evento"] or "")[:10]
        mud["data_evento"] = d if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) else ""
    if mud:
        mud["atualizado_em"] = _agora_iso()
        atelier.BASE.upd("prospects", pid, mud)
    return {"ok": True}


@router.post("/api/atelier/prospects/{pid}/responder")
async def prospect_responder(pid: str, request: Request):
    _ctx(request, "responder pelo Instagram")
    p = atelier.BASE.get("prospects", pid)
    if not p or not p.get("ig_id"):
        raise HTTPException(409, "Este prospect não veio do Instagram Direct.")
    if not _env("IG_ACCESS_TOKEN"):
        raise HTTPException(503, "Falta o token do Instagram no Render (IG_ACCESS_TOKEN).")
    texto = str((await request.json()).get("texto") or "").strip()[:1000]
    if not texto:
        raise HTTPException(422, "Escreva a mensagem.")
    try:
        enviar_dm(str(p["ig_id"]), texto)
    except Exception as e:
        raise HTTPException(502, f"O Instagram recusou: {str(e)[:160]}. Só dá para responder até 24 h depois da última mensagem dela.")
    hist = (list(p.get("mensagens") or []) + [{"de": "lila", "canal": "instagram", "texto": texto, "em": _agora_iso()}])[-200:]
    atelier.BASE.upd("prospects", pid, {"mensagens": hist, "atualizado_em": _agora_iso(),
                                         "etapa": "conversa" if p.get("etapa") in (None, "", "novo") else p.get("etapa")})
    return {"ok": True}


# ══════════════════════════════════════════════════════════════════════════════
# ACESSOS ao link /lila (e ao app instalado) — contador econômico
#   o app manda 1 "visita" por abertura; junta na memória e grava 1 vez a cada 10 min
#   (coleção lila_acessos, 1 documento por mês: {"dias": {"AAAA-MM-DD": {visitas, unicos, app, link, instagram, whatsapp, direto, outro}}})
# ══════════════════════════════════════════════════════════════════════════════
COL_ACESSOS = "lila_acessos"
_acc = {"meses": {}, "sujo": set(), "t": 0.0, "lock": threading.Lock()}
CAMPOS_ACESSO = ("visitas", "unicos", "app", "link", "instagram", "whatsapp", "direto", "outro")


def _mes_acessos(mes: str) -> dict:
    if mes not in _acc["meses"]:
        try:
            s = banco.db_lila().collection(COL_ACESSOS).document(mes).get(timeout=banco.TIMEOUT)
            _acc["meses"][mes] = (s.to_dict() or {}).get("dias", {}) if s.exists else {}
        except Exception:  # noqa: BLE001
            _acc["meses"][mes] = {}
    return _acc["meses"][mes]


def _gravar_acessos(forcar: bool = False):
    if not _acc["sujo"] or (not forcar and time.time() - _acc["t"] < 600):
        return
    with _acc["lock"]:
        sujos, _acc["sujo"] = set(_acc["sujo"]), set()
        _acc["t"] = time.time()
    for mes in sujos:
        try:
            banco.db_lila().collection(COL_ACESSOS).document(mes).set({"dias": _acc["meses"].get(mes, {})}, timeout=banco.TIMEOUT)
        except Exception:  # noqa: BLE001
            _acc["sujo"].add(mes)


def _origem(ref: str) -> str:
    r = (ref or "").lower()
    if "instagram" in r or r == "ig":
        return "instagram"
    if "whatsapp" in r or "wa.me" in r:
        return "whatsapp"
    return "direto" if not r else "outro"


@router.post("/api/lila-publico/visita", include_in_schema=False)
async def visita(request: Request):
    try:
        c = await request.json()
    except Exception:  # noqa: BLE001
        c = {}
    import lila_ajustes as AJ
    hoje = AJ.agora_local().date().isoformat()
    with _acc["lock"]:
        dia = _mes_acessos(hoje[:7]).setdefault(hoje, {k: 0 for k in CAMPOS_ACESSO})
        dia["visitas"] = dia.get("visitas", 0) + 1
        if c.get("novo"):
            dia["unicos"] = dia.get("unicos", 0) + 1
        via = "app" if c.get("via") == "app" else "link"
        dia[via] = dia.get(via, 0) + 1
        o = _origem(str(c.get("ref") or ""))
        dia[o] = dia.get(o, 0) + 1
        _acc["sujo"].add(hoje[:7])
    threading.Thread(target=_gravar_acessos, daemon=True).start()
    return {"ok": True}


@router.get("/api/atelier/acessos")
def acessos(request: Request):
    import lila_ajustes as AJ
    atelier._ctx(request)
    hoje = AJ.agora_local().date()
    meses = sorted({(hoje - timedelta(days=i)).isoformat()[:7] for i in range(60)})
    dias = {}
    for m in meses:
        dias.update(_mes_acessos(m))
    serie = []
    for i in range(29, -1, -1):
        d = (hoje - timedelta(days=i)).isoformat()
        serie.append({"dia": d, **{k: (dias.get(d) or {}).get(k, 0) for k in CAMPOS_ACESSO}})

    def soma(n):
        out = {k: 0 for k in CAMPOS_ACESSO}
        for i in range(n):
            for k in CAMPOS_ACESSO:
                out[k] += (dias.get((hoje - timedelta(days=i)).isoformat()) or {}).get(k, 0)
        return out
    return {"hoje": soma(1), "d7": soma(7), "d30": soma(30), "serie": serie}
