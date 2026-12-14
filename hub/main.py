"""
hub/main.py — Hub Wendley Desenvolvimento (Menu Túnel)
─────────────────────────────────────────────────────────────────────────────
Casca em FastAPI que roda no Render (plano Free) e serve:

    /                 → home.html (o "túnel": menu lateral + abas + iframes)
    /api/modulos      → catálogo de tudo que aparece no menu
    /m/<slug>         → um módulo HTML descoberto automaticamente
    /m/<slug>/<arq>   → arquivos auxiliares de um módulo em pasta (css, js, img)
    /login            → tela de entrada (todo o resto exige login)
    /configuracoes    → engrenagem: aparência, usuários e permissões, conta
    /api/auth/*  /api/eu  /api/admin/*   → acesso.py (login, usuários, permissões)
    /api/dados/<modulo>/<colecao>        → dados.py  (dados com permissão por campo)
    /api/weduca/*     → weduca.py (WEDUCA: feed, aprendizagem… o conteúdo das pessoas vira base da IA)
    /api/agente/*     → agente.py (Agente IA do topo — static/agente.js; permissões em
                        Configurações → Usuários → "Agente IA (topo)")
    /cliente/         → APP DO CLIENTE (público, CPF + e-mail): pedidos, chamados e chat com o Atendimento
                        — cliente_app.py · static/cliente/
    /healthz          → health check do Render (obrigatório)
    /api/diag         → diagnóstico (Firestore conecta? quantos módulos?)

O main.py da RAIZ do repo (Streamlit) NÃO é usado nem tocado por este serviço.
Ele continua no Streamlit Cloud e aparece aqui dentro como um "sistema
externo" (iframe). O Render roda SÓ esta pasta (Root Directory = hub).

COMO ADICIONAR UM MÓDULO NOVO (sem mexer neste arquivo):
    Opção A — arquivo único:   hub/modulos/painel-do-dia.html
    Opção B — pasta própria:   hub/modulos/medidas/index.html  (+ css/js/img)

    O nome do arquivo/pasta vira o endereço: /m/painel-do-dia
    (use só letras minúsculas, números, "-" ou "_").

    No <head> do módulo, opcionalmente:
        <title>Painel do Dia</title>
        <meta name="hub-icone"     content="grafico">   ← nome de ícone ou emoji
        <meta name="hub-cor"       content="#22d3ee">   ← cor do brilho (opcional)
        <meta name="hub-grupo"     content="Operacional">
        <meta name="hub-ordem"     content="10">
        <meta name="hub-descricao" content="Tudo que vence hoje">
        <meta name="hub-oculto"    content="1">   ← não aparece no menu

    Permissões controláveis (aparecem em Configurações → Usuários):
        <script type="application/json" id="hub-permissoes">
          {"acoes":{"acessar":"Abrir","incluir":"Criar","editar":"Editar","excluir":"Excluir"},
           "campos":{"titulo":"Título","valor":"Valor"}}
        </script>

Render — configuração do Web Service:
    Root Directory : hub
    Build Command  : pip install -r requirements.txt
    Start Command  : uvicorn main:app --host 0.0.0.0 --port $PORT
    Instance Type  : Free
    Health Check   : /healthz
    Env vars       : HUB_ADMIN_USUARIO  = seu login de administrador de fábrica
                     HUB_ADMIN_SENHA    = a senha dele (forte!)
                     HUB_SEGREDO        = texto longo e aleatório (assina as sessões)
                     FIRESTORE_CREDS    = JSON cru da service account (usuários e dados)
                     LILA_STREAMLIT_URL = https://<seu-app>.streamlit.app/
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutTimeout
from html.parser import HTMLParser
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

import acesso
import banco
import dados
import passagens
import erp
import cargas_plano
import wlogistica
import wrouter
import secretaria
import sistema
import tickets
import web_proxy
import atelier
import relatorios_publico
import lila_vitrine
import lila_cliente
import lila_ajustes
import lila_migracao
import relatorios_lembretes
import governanca
import cliente_app
import regua
import promocoes
import agente
import weduca
import adm
import portal_terceiros

VERSAO = "3.28.0"

BASE = Path(__file__).resolve().parent
PASTA_MODULOS = BASE / "modulos"
# aceita hub/static/home.html (preferido) ou hub/home.html
HOME_CANDIDATOS = [BASE / "static" / "home.html", BASE / "home.html"]


def _home_html() -> Path | None:
    return next((p for p in HOME_CANDIDATOS if p.is_file()), None)

SLUG_OK = re.compile(r"^[a-z0-9][a-z0-9_-]{0,60}$")
SEM_CACHE = {"Cache-Control": "no-cache, must-revalidate"}

# ══════════════════════════════════════════════════════════════════════════════
# SISTEMAS EXTERNOS — abertos por URL dentro do túnel (iframe)
# Para trocar sem mexer no código: env var SISTEMAS_EXTERNOS_JSON com uma lista
# no mesmo formato abaixo.
# ══════════════════════════════════════════════════════════════════════════════
# O Lila Closet virou módulo de verdade (modulos/lila-closet.html, mesmo id) —
# por isso não há mais sistema externo padrão.
SISTEMAS_EXTERNOS_PADRAO: list[dict] = []


def _com_embed(url: str) -> str:
    """Apps do Streamlit Cloud abrem sem a barra/menu do Streamlit quando
    recebem ?embed=true — colocado aqui para não depender da env var."""
    if ".streamlit.app" in url and "embed=" not in url:
        url += ("&" if "?" in url else "?") + "embed=true"
    return url


def sistemas_externos() -> list[dict]:
    bruto = os.environ.get("SISTEMAS_EXTERNOS_JSON", "").strip()
    lista = SISTEMAS_EXTERNOS_PADRAO
    if bruto:
        try:
            lista = json.loads(bruto)
        except json.JSONDecodeError:
            print("[hub] SISTEMAS_EXTERNOS_JSON inválido — usando o padrão.")
    saida = []
    for s in lista:
        if not s.get("id") or not s.get("url"):
            continue  # sem URL configurada → não aparece no menu
        s = {**s, "url": _com_embed(s["url"])}
        saida.append({
            "id": str(s["id"]),
            "titulo": s.get("titulo") or s["id"],
            "icone": s.get("icone") or "globo",
            "cor": s.get("cor") or "",
            "grupo": s.get("grupo") or "Sistemas",
            "ordem": int(s.get("ordem", 0)),
            "descricao": s.get("descricao") or "",
            "url": s["url"],
            "tipo": "externo",
        })
    return saida


# ══════════════════════════════════════════════════════════════════════════════
# DESCOBERTA AUTOMÁTICA DE MÓDULOS HTML
# ══════════════════════════════════════════════════════════════════════════════
class _LeitorMeta(HTMLParser):
    """Lê só <title> e <meta name="hub-*"> do começo do arquivo."""

    def __init__(self) -> None:
        super().__init__()
        self.meta: dict[str, str] = {}
        self.titulo = ""
        self.permissoes = ""
        self._no_title = False
        self._no_perm = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "title":
            self._no_title = True
        elif tag == "script" and a.get("id") == "hub-permissoes":
            self._no_perm = True
        elif tag == "meta":
            nome = (a.get("name") or "").lower()
            if nome.startswith("hub-"):
                self.meta[nome[4:]] = (a.get("content") or "").strip()

    def handle_endtag(self, tag):
        if tag == "title":
            self._no_title = False
        elif tag == "script":
            self._no_perm = False

    def handle_data(self, data):
        if self._no_title:
            self.titulo += data
        elif self._no_perm:
            self.permissoes += data


def _ler_metadados(arquivo: Path) -> dict:
    leitor = _LeitorMeta()
    try:
        with arquivo.open("r", encoding="utf-8", errors="ignore") as f:
            leitor.feed(f.read(64_000))  # o <head> basta
    except OSError:
        pass
    esquema = None
    if leitor.permissoes.strip():
        try:
            esquema = json.loads(leitor.permissoes)
        except json.JSONDecodeError:
            print(f"[hub] JSON de permissões inválido em {arquivo.name} — usando só 'acessar'.")
    return {"titulo": leitor.titulo.strip(), **leitor.meta, "_esquema": esquema}


def _arquivo_do_modulo(slug: str) -> Path | None:
    if not SLUG_OK.match(slug):
        return None
    unico = PASTA_MODULOS / f"{slug}.html"
    if unico.is_file():
        return unico
    em_pasta = PASTA_MODULOS / slug / "index.html"
    if em_pasta.is_file():
        return em_pasta
    return None


def modulos_internos() -> list[dict]:
    if not PASTA_MODULOS.is_dir():
        return []
    vistos: dict[str, Path] = {}
    for p in sorted(PASTA_MODULOS.iterdir()):
        if p.name.startswith((".", "_")):
            continue
        if p.is_file() and p.suffix.lower() == ".html":
            slug = p.stem
        elif p.is_dir() and (p / "index.html").is_file():
            slug = p.name
        else:
            continue
        if not SLUG_OK.match(slug):
            print(f"[hub] ignorado '{p.name}': use só minúsculas, números, '-' ou '_'.")
            continue
        vistos.setdefault(slug, _arquivo_do_modulo(slug))

    saida = []
    for slug, arq in vistos.items():
        if arq is None:
            continue
        m = _ler_metadados(arq)
        if m.get("oculto") in ("1", "true", "sim"):
            continue
        try:
            ordem = int(m.get("ordem", 100))
        except ValueError:
            ordem = 100
        try:   # <meta name="hub-secoes"> — um módulo com várias seções no menu (ex.: WEDUCA: Feed, Aprendizagem…)
            secoes = json.loads(m["secoes"]) if m.get("secoes") else None
        except json.JSONDecodeError:
            secoes = None
        saida.append({
            "secoes": secoes,
            "id": slug,
            "titulo": m.get("titulo") or slug.replace("-", " ").replace("_", " ").title(),
            "icone": m.get("icone") or "documento",
            "cor": m.get("cor") or "",
            "grupo": m.get("grupo") or "Módulos",
            "ordem": ordem,
            "descricao": m.get("descricao") or "",
            "url": f"/m/{slug}",
            "tipo": "interno",
            "_esquema": m.get("_esquema"),
        })
    return saida


# ══════════════════════════════════════════════════════════════════════════════
# FIRESTORE — criado sob demanda (NUNCA no import: no PQI isso travava o gRPC)
# ══════════════════════════════════════════════════════════════════════════════
db = banco.db  # conexão única (banco.py)


# ══════════════════════════════════════════════════════════════════════════════
# CATÁLOGO + ESQUEMAS DE PERMISSÃO
# ══════════════════════════════════════════════════════════════════════════════
def catalogo() -> list[dict]:
    internos = modulos_internos()
    ids = {i["id"] for i in internos}
    itens = [e for e in sistemas_externos() if e["id"] not in ids] + internos   # módulo interno tem prioridade
    itens.sort(key=lambda i: (i["ordem"], i["titulo"].lower()))
    return itens


# Recursos sem página no menu, mas com permissões em Configurações → Usuários (ex.: o Agente IA do topo)
RECURSOS = [agente.RECURSO]


def _com_governanca(slug: str, e: dict | None) -> dict:
    """Esquema do módulo + abas e campos da governança (governanca.py)."""
    esq = acesso.normalizar_esquema(e)
    esq["abas"] = governanca.abas_do(slug)
    esq["campos"] = {**esq["campos"], **{k: v for k, v in governanca.campos_do(slug).items() if k not in esq["campos"]}}
    return esq


def esquema_do_modulo(slug: str) -> dict | None:
    for i in catalogo() + RECURSOS:
        if i["id"] == slug:
            return _com_governanca(slug, i.get("_esquema"))
    return None


def modulos_com_esquema() -> list[dict]:
    return [{k: v for k, v in i.items() if k != "_esquema"} | {"esquema": _com_governanca(i["id"], i.get("_esquema"))}
            for i in catalogo() + RECURSOS]


acesso.obter_esquema = esquema_do_modulo
acesso.listar_modulos = modulos_com_esquema


def _pagina(nome: str) -> FileResponse:
    arq = BASE / "static" / nome
    if not arq.is_file():
        raise HTTPException(500, f"static/{nome} não encontrado")
    return FileResponse(arq, media_type="text/html", headers=SEM_CACHE)


def _ir_para_login(request: Request) -> RedirectResponse:
    from urllib.parse import quote
    return RedirectResponse("/login?volta=" + quote(request.url.path), status_code=303)


_SEM_ACESSO = """<!doctype html><meta charset="utf-8"><title>Sem acesso</title>
<body style="margin:0;min-height:100vh;display:grid;place-items:center;background:#05060a;color:#eef0f5;font:15px Inter,system-ui,sans-serif">
<div style="text-align:center;max-width:380px;padding:24px"><div style="font-size:2.4rem">🔒</div>
<h2 style="font-weight:600;margin:10px 0 6px">Sem acesso a este módulo</h2>
<p style="color:#a3a9b8;line-height:1.6">Peça ao administrador para liberar o acesso em Configurações → Usuários.</p></div>"""


# ══════════════════════════════════════════════════════════════════════════════
# APP
# ══════════════════════════════════════════════════════════════════════════════
app = FastAPI(title="Wendley Desenvolvimento", version=VERSAO, docs_url=None, redoc_url=None)


@app.exception_handler(Exception)
async def _erro_inesperado(request: Request, exc: Exception):
    """Em vez de um "HTTP 500" mudo, devolve o motivo — aparece na tela e no log do Render."""
    import traceback
    traceback.print_exc()
    if isinstance(exc, banco.SemBanco):
        return JSONResponse({"detail": str(exc)}, status_code=503)
    if banco.eh_cota(exc):
        p = request.url.path
        if not _livre_sem_cota(p):
            banco.marcar_sem_cota()      # a cota que acabou é a do banco de sempre
        return JSONResponse({"detail": banco.MSG_COTA}, status_code=503)
    nome = type(exc).__name__
    msg = str(exc).split("\n")[0][:300]
    dica = ""
    if "Permission" in nome or "403" in msg:
        dica = " — a service account não tem permissão no Firestore (papel 'Cloud Datastore User')."
    elif "Deadline" in nome or "Timeout" in nome:
        dica = " — o Firestore demorou a responder; tente de novo em alguns segundos."
    elif "NotFound" in nome:
        dica = " — o banco Firestore não existe nesse projeto (crie em Firebase → Firestore Database)."
    return JSONResponse({"detail": f"Erro no servidor: {nome}: {msg}{dica}"}, status_code=500)
# Serviço da ORIGEM SEPARADA do módulo Web (WEB_PROXY_ORIGEM): ali só o modo hub
# responde. Nada do hub (telas, API, login) existe nesse endereço.
LILA_ROTAS = ("/lila", "/api/lila-publico", "/api/lila-cliente", "/api/atelier", "/m/lila-closet")
# núcleo no banco próprio: entrar, o menu, a marca e as próprias configurações não dependem do banco de sempre
NUCLEO_ROTAS = ("/login", "/api/auth", "/api/eu", "/api/modulos", "/api/marca", "/api/diag", "/favicon", "/manifest", "/sw.js")


# Passagens + Secretário + app de Relatórios no banco próprio (TEOCRACIA_BANCO=novo)
TEO_ROTAS = ("/api/passagens", "/api/secretaria", "/m/passagens", "/m/secretaria")
TEO_PUBLICAS = ("/relatorios", "/api/relatorios-publico")


def _livre_sem_cota(p: str) -> bool:
    """Endereços que NÃO usam o banco de sempre (continuam funcionando quando a cota dele acaba)."""
    if banco.teocracia_proprio() and banco.nucleo_proprio():
        if p.startswith(TEO_ROTAS + TEO_PUBLICAS):
            return True
        partes = p.split("/", 2)          # /<empresa>/relatorios/… e /<empresa>/api/relatorios-publico/…
        if len(partes) == 3 and ("/" + partes[2]).startswith(TEO_PUBLICAS):
            return True
    if banco.lila_no_banco_novo() and p.startswith(LILA_ROTAS):
        return bool(banco.nucleo_proprio()) or p.startswith(("/lila", "/api/lila-publico", "/api/lila-cliente"))
    return banco.nucleo_proprio() and (p == "/" or p.startswith(NUCLEO_ROTAS))


@app.middleware("http")
async def _banco_sem_cota(request: Request, call_next):
    """Cota do Firestore estourada: responde na hora (sem prender o servidor esperando o Google)."""
    p = request.url.path
    if banco.sem_cota() and not _livre_sem_cota(p) and not p.startswith("/static/") and p not in ("/api/diag", "/healthz", "/_stcore/health", "/ping"):
        if p.startswith("/api/") or "json" in (request.headers.get("accept") or ""):
            return JSONResponse({"detail": banco.MSG_COTA}, status_code=503)
        return HTMLResponse(_PAGINA_COTA, status_code=503, headers={"Retry-After": "1800"})
    return await call_next(request)


_PAGINA_COTA = """<!doctype html><html lang="pt-BR"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Volto já · Wendley Desenvolvimento</title><body style="margin:0;min-height:100vh;display:grid;place-items:center;background:#f6f7fb;
font:15px/1.6 Inter,system-ui,sans-serif;color:#1f2330;text-align:center;padding:24px"><div style="max-width:440px">
<div style="font-size:44px">⏳</div><h2 style="margin:10px 0 6px">Pausa no banco de dados</h2>
<p style="color:#5b6172">O limite diário gratuito do banco foi atingido. O sistema volta sozinho quando a cota renovar,
por volta das <b>5h (horário de Brasília)</b>. Nenhum dado foi perdido.</p></div></body></html>"""


@app.middleware("http")
async def _so_web_na_origem_separada(request: Request, call_next):
    if web_proxy.HOST_WEB and (request.headers.get("host") or "").split(":")[0].lower() == web_proxy.HOST_WEB:
        if not (request.url.path in ("/web/p", "/web/r", "/web/c", "/healthz", "/_stcore/health", "/ping")):
            return JSONResponse({"detail": "Este endereço só serve o modo hub do módulo Web."}, status_code=404)
    return await call_next(request)


# API de cada módulo → módulos que a usam (se nenhum estiver ligado na empresa, a API fecha).
API_MODULO = {"atelier": ["lila-closet"], "passagens": ["passagens"], "secretaria": ["secretaria"], "weduca": ["weduca"],
              "wlog": ["wlogistica"], "web": ["web"], "agente": ["agente"], "erp": ["erp", "tickets", "wrouter", "wlogistica"],
              "tickets": ["tickets", "erp"], "promo": ["tickets"], "wrouter": ["wrouter"], "adm": ["adm"], "terceiros": ["adm"]}


def _api_desligada(caminho: str) -> bool:
    p = caminho.split("/")
    if len(p) < 3 or p[1] != "api":
        return False
    if p[2] == "dados" and len(p) > 3:
        return not acesso.modulo_liberado(p[3])
    if p[2] == "wrouter" and len(p) > 3 and p[3] == "app":
        return False   # app do motorista: sessão própria, fora das empresas
    mods = API_MODULO.get(p[2])
    return bool(mods) and not any(acesso.modulo_liberado(m) for m in mods)


# LINKS PÚBLICOS POR EMPRESA: /<empresa>/relatorios/, /<empresa>/motorista/, /<empresa>/cliente/, /<empresa>/atendimento/, /<empresa>/entrega/<código>
# (a principal continua sem prefixo). O app chama /<empresa>/api/… e aqui o endereço volta ao normal, já na empresa certa.
APPS_PUBLICOS = {"cliente": ["tickets"], "atendimento": ["tickets"], "pesquisa": ["tickets"], "motorista": ["wrouter"], "entrega": ["wrouter"], "relatorios": ["secretaria"],
                 "terceiros": ["adm"]}
APIS_PUBLICAS = {"cliente": ["tickets"], "pesquisa": ["tickets"], "wrouter": ["wrouter"], "entrega": ["wrouter"], "relatorios-publico": ["secretaria"],
                 "terceiros": ["adm"]}
_LINK_FECHADO = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Link indisponível</title>
<body style="margin:0;min-height:100vh;display:grid;place-items:center;background:#05060a;color:#eef0f5;font:15px Inter,system-ui,sans-serif">
<div style="text-align:center;max-width:380px;padding:24px"><div style="font-size:2.4rem">🔗</div><h2 style="font-weight:600;margin:10px 0 6px">Link indisponível</h2>
<p style="color:#a3a9b8;line-height:1.6">Este endereço não está ativo. Confira o link com quem enviou.</p></div>"""


def _link_publico(caminho: str):
    """('/loja/cliente/x') → ('loja', '/cliente/x', módulos) · None se não é link público de empresa."""
    p = caminho.split("/")
    if len(p) < 3 or not p[1] or p[1] in acesso.RESERVADOS or p[1] == banco.PRINCIPAL:
        return None
    app_ = p[2]
    if app_ == "api":
        mods = APIS_PUBLICAS.get(p[3] if len(p) > 3 else "")
        if mods and p[3] == "wrouter" and (len(p) < 5 or p[4] != "app"):
            mods = None   # da API do WROUTER, só o app do motorista é público
    else:
        mods = APPS_PUBLICOS.get(app_)
    if not mods:
        return None
    try:
        if not acesso.EMPRESAS.obter(p[1]):
            return None
    except Exception:  # noqa: BLE001
        return None
    return p[1], "/" + "/".join(p[2:]), mods


# EMPRESAS: cada requisição trabalha na empresa de quem está logado (o super ADM escolhe a dele).
# Tudo o que os módulos gravam/leem no Firestore passa por banco.db(), que separa por empresa.
async def _governanca(u: dict, request: Request) -> str | None:
    from starlette.concurrency import run_in_threadpool
    caminho, metodo = request.url.path, request.method
    achado = governanca.localizar(metodo, caminho)
    if not achado:
        return None
    corpo = None
    if achado[3] is not None:   # rota compartilhada: a aba sai das chaves do corpo
        try:
            corpo = json.loads((await request.body()) or b"{}")
        except Exception:  # noqa: BLE001
            corpo = {}

    def perm(slug):
        esq = esquema_do_modulo(slug)
        return acesso.permissoes(u, slug, esq) if esq is not None else None
    return await run_in_threadpool(governanca.checar, {**u, "super": acesso.eh_super(u)}, metodo, caminho, corpo if isinstance(corpo, dict) else {}, perm)


@app.middleware("http")
async def _empresa_da_requisicao(request: Request, call_next):
    from starlette.concurrency import run_in_threadpool
    link = await run_in_threadpool(_link_publico, request.url.path) if request.url.path.count("/") >= 2 else None
    if link:
        eid, caminho, mods = link
        tk = banco.definir_empresa(eid)
        try:
            e = acesso.EMPRESAS.obter(eid) or {}
            if e.get("ativo", True) is False or not any(acesso.modulo_liberado(m) for m in mods):
                return HTMLResponse(_LINK_FECHADO, status_code=404)
            request.scope["path"] = caminho
            request.scope["raw_path"] = caminho.encode()
            return await call_next(request)
        finally:
            banco._EMPRESA.reset(tk)
    try:
        u = await run_in_threadpool(acesso.usuario_da_requisicao, request) if request.cookies.get(acesso.COOKIE) else None
        eid = acesso.empresa_da_requisicao(u, request)
    except Exception:  # noqa: BLE001
        eid = banco.PRINCIPAL
    tk = banco.definir_empresa(eid)
    try:
        if eid != banco.PRINCIPAL and _api_desligada(request.url.path):
            return JSONResponse({"detail": "Este módulo não está liberado para esta empresa."}, status_code=403)
        if u and request.url.path.startswith("/api/"):   # GOVERNANÇA: aba e nível de cada rota (governanca.py)
            bloqueio = await _governanca(u, request)
            if bloqueio:
                return JSONResponse({"detail": bloqueio}, status_code=403)
        return await call_next(request)
    finally:
        banco._EMPRESA.reset(tk)


app.include_router(acesso.router)
app.include_router(dados.router)
app.include_router(passagens.router)
app.include_router(erp.router)
app.include_router(cargas_plano.router)   # ERP · planejamento de cargas (puxar pedidos, sugerir cargas)
app.include_router(wlogistica.router)   # WLOGISTICA — armazém (montagem, doca, retorno, apontamentos)
app.include_router(secretaria.router)
import secretaria_partes   # [dez/2026] Secretário › Partes: designações automáticas
secretaria_partes.ligar(app)
app.include_router(tickets.router)
app.include_router(promocoes.router)
app.include_router(web_proxy.router)
app.include_router(atelier.router)
app.include_router(relatorios_publico.router)
app.include_router(lila_vitrine.router)
app.include_router(lila_cliente.router)
app.include_router(lila_ajustes.router)
app.include_router(lila_migracao.router)
app.include_router(relatorios_lembretes.router)
app.include_router(wrouter.router)   # WROUTER — /motorista/ (app), /entrega/<código> (cliente) e /api/wrouter/*
app.include_router(cliente_app.router)   # App do cliente — /cliente/ e /api/cliente/* (públicos, sessão própria)
app.include_router(regua.router)   # Pesquisas CSAT/NPS — /pesquisa/<token> e /api/pesquisa/* (públicos, link assinado)
app.include_router(sistema.router)   # /ping (DEV ↔ PQI se acordam) + painel Configurações › Sistema
app.include_router(adm.router)   # ADM — demandas a terceiros (laudo, montagem, peça, visita) + e-mail Gmail
app.include_router(portal_terceiros.router)   # Portal dos terceiros — /terceiros/ e /api/terceiros/* (públicos, sessão própria)
app.include_router(weduca.router)   # WEDUCA — feed/aprendizagem; o conteúdo vira base da IA do topo
agente.FONTES_EXTRAS.append(weduca.base_conhecimento)
agente.ORIGENS["weduca"] = {"nao_resolveu": weduca.nao_resolveu, "ajustar": weduca.ajustar}
agente.ligar(app)   # Agente IA do topo — /api/agente/* (static/agente.js)
# nenhuma empresa pode se chamar como um endereço do hub (/api, /login, /cliente…)
acesso.RESERVADOS |= {r.path.split("/")[1].split("{")[0] for r in app.routes if getattr(r, "path", "").count("/") >= 1} - {""}
_inicio = time.time()


@app.on_event("startup")
def _despertar():
    sistema.iniciar()


@app.get("/healthz")
@app.get("/_stcore/health")
def healthz():
    return {"ok": True, "versao": VERSAO}


# App instalável (PWA): o service worker precisa sair da raiz para valer no site inteiro.
# Público de propósito — não tem dado nenhum, só deixa o navegador oferecer "Instalar app".
@app.get("/sw.js", include_in_schema=False)
def service_worker():
    return FileResponse(BASE / "static" / "app" / "sw.js", media_type="application/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/app.webmanifest", include_in_schema=False)
def manifesto_app():
    return FileResponse(BASE / "static" / "app" / "manifest.webmanifest", media_type="application/manifest+json",
                        headers={"Cache-Control": "no-cache"})


@app.get("/login")
def login(request: Request):
    if acesso.usuario_da_requisicao(request):
        return RedirectResponse("/", status_code=303)
    return _pagina("login.html")


@app.get("/configuracoes")
def configuracoes(request: Request):
    if not acesso.usuario_da_requisicao(request):
        return _ir_para_login(request)
    return _pagina("configuracoes.html")


@app.get("/")
def home(request: Request):
    if not acesso.usuario_da_requisicao(request):
        return _ir_para_login(request)
    home_html = _home_html()
    if home_html is None:
        raise HTTPException(500, "home.html não encontrado (procurei em hub/static/ e hub/)")
    return FileResponse(home_html, media_type="text/html", headers=SEM_CACHE)


GRUPO_PRINCIPAL = "Parque Aliança"   # grupo do menu que, numa empresa duplicada, ganha o nome dela


def _no_menu(i: dict) -> list:
    """Item do menu lateral. Módulo com seções vira um GRUPO com uma entrada por seção (mesma página,
    ?s=<seção>; a permissão continua sendo a do módulo — Configurações mostra um item só)."""
    base = {k: v for k, v in i.items() if k not in ("_esquema", "secoes")}
    if not i.get("secoes"):
        return [base]
    return [{**base, "id": f"{i['id']}-{s['id']}", "base": i["id"], "titulo": s.get("titulo") or s["id"], "icone": s.get("icone") or i["icone"],
             "descricao": s.get("descricao") or "", "grupo": i["titulo"], "ordem": i["ordem"] + n / 100,
             "url": f"{i['url']}?s={s['id']}"} for n, s in enumerate(i["secoes"]) if s.get("id")]


@app.get("/api/modulos")
def api_modulos(request: Request):
    u = acesso.exigir_usuario(request)
    itens = [x for i in catalogo() if acesso.pode_acessar(u, i["id"]) for x in _no_menu(i)]
    e = acesso.EMPRESAS.obter(banco.empresa_atual()) or {}
    if banco.empresa_atual() != banco.PRINCIPAL:   # nome da empresa no lugar de "Parque Aliança" (menu e cabeçalho)
        nome = e.get("nome") or banco.empresa_atual()
        itens = [{**x, "grupo": nome} if x.get("grupo") == GRUPO_PRINCIPAL else x for x in itens]
    return JSONResponse({"versao": VERSAO, "itens": itens, "usuario": acesso.publico(u),
                         "empresa": {"id": banco.empresa_atual(), "nome": e.get("nome") or banco.empresa_atual()}}, headers=SEM_CACHE)


# LOGO DA EMPRESA: iniciais + estilo (Configurações → Aparência). O desenho é feito na tela (Aurora.marca).
ESTILOS_LOGO = {"vidro", "grafite", "ouro", "aurora", "oceano", "esmeralda", "coral", "neon"}


@app.get("/api/marca")
def api_marca(request: Request):
    acesso.exigir_usuario(request)
    m = (acesso.EMPRESAS.obter(banco.empresa_atual()) or {}).get("marca") or {}
    return JSONResponse({"iniciais": m.get("iniciais") or "", "estilo": m.get("estilo") or "vidro"}, headers=SEM_CACHE)


@app.put("/api/marca")
async def api_marca_salvar(request: Request):
    acesso.exigir_admin(request)
    c = await request.json()
    ini = re.sub(r"[^A-Z0-9&]", "", unicodedata.normalize("NFD", str(c.get("iniciais") or "")).encode("ascii", "ignore").decode().upper())[:3]
    est = c.get("estilo") if c.get("estilo") in ESTILOS_LOGO else "vidro"
    eid = banco.empresa_atual()
    e = dict(acesso.EMPRESAS.obter(eid) or {})
    e["marca"] = {"iniciais": ini, "estilo": est} if ini else {}
    if eid == banco.PRINCIPAL:
        e.pop("modulos", None)   # a principal sempre tem todos (não grava o None calculado)
        if e.get("nome") == "Empresa principal":
            e.pop("nome", None)
    acesso.EMPRESAS.salvar(eid, e)
    return {"iniciais": ini, "estilo": est}


@app.get("/m/{slug}")
def modulo(slug: str, request: Request):
    u = acesso.usuario_da_requisicao(request)
    if not u:
        return _ir_para_login(request)
    arq = _arquivo_do_modulo(slug)
    if arq is None:
        raise HTTPException(404, f"Módulo '{slug}' não encontrado em hub/modulos/")
    if not acesso.pode_acessar(u, slug):
        return HTMLResponse(_SEM_ACESSO, status_code=403)
    esq = esquema_do_modulo(slug)
    extra = governanca.estilo_abas_ocultas(acesso.permissoes(u, slug, esq) if esq else None, slug)
    if not extra:
        return FileResponse(arq, media_type="text/html", headers=SEM_CACHE)
    html = arq.read_text(encoding="utf-8")
    html = html.replace("</head>", extra + "</head>", 1) if "</head>" in html else extra + html
    return HTMLResponse(html, headers=SEM_CACHE)


@app.get("/m/{slug}/{caminho:path}")
def arquivo_do_modulo(slug: str, caminho: str, request: Request):
    if not SLUG_OK.match(slug):
        raise HTTPException(404)
    if not acesso.pode_acessar(acesso.usuario_da_requisicao(request), slug):
        raise HTTPException(403)
    pasta = (PASTA_MODULOS / slug).resolve()
    alvo = (pasta / caminho).resolve()
    # trava contra "../" — só serve o que está dentro da pasta do módulo
    if pasta not in alvo.parents or not alvo.is_file():
        raise HTTPException(404)
    return FileResponse(alvo, headers=SEM_CACHE)


@app.get("/api/diag")
def diag(request: Request):
    u = None if (banco.sem_cota() and not banco.nucleo_proprio()) else acesso.usuario_da_requisicao(request)
    resultado = {
        "versao": VERSAO,
        "no_ar_ha_seg": int(time.time() - _inicio),
        "firestore_configurado": banco.configurado(),
        "firestore": "não testado",
        "admin_fabrica_configurado": bool(acesso.ADMIN_FAB_LOGIN and acesso.ADMIN_FAB_SENHA),
        "segredo_temporario": acesso.SEGREDO_TEMPORARIO,
    }
    if u and u.get("admin"):
        resultado["modulos_internos"] = [m["id"] for m in modulos_internos()]
        resultado["sistemas_externos"] = [s["id"] for s in sistemas_externos()]
    resultado["nucleo"] = banco.estado_nucleo()
    resultado["teocracia"] = banco.estado_teocracia()
    if banco.sem_cota():
        resultado["firestore"] = "cota diária estourada (429) — volta ~5h de Brasília"
        resultado["vigia"] = banco.estado_vigia()
    elif resultado["firestore_configurado"]:
        # timeout para nunca pendurar a rota se o gRPC travar
        # (sem "with": o with esperaria a thread travada e penduraria a rota)
        ex = ThreadPoolExecutor(max_workers=1)
        fut = ex.submit(lambda: db().collection("config").document("_diag").get(timeout=6, retry=None))   # sem retry: mostra o erro real (ex.: cota estourada)
        try:
            fut.result(timeout=8)
            resultado["firestore"] = "ok"
            resultado["vigia"] = banco.estado_vigia()
        except FutTimeout:
            resultado["firestore"] = "timeout (8s)"
            resultado["vigia"] = banco.estado_vigia()
        except Exception as e:  # noqa: BLE001
            resultado["firestore"] = f"erro: {type(e).__name__}: {e}"
        finally:
            ex.shutdown(wait=False)
    return resultado


# ══════════════════════════════════════════════════════════════════════════════
# KIT VISUAL COMPARTILHADO — /static/aurora.css e /static/aurora.js
# (usado por todos os módulos: <link href="/static/aurora.css?v=1">)
# ══════════════════════════════════════════════════════════════════════════════
app.mount("/static", StaticFiles(directory=str(BASE / "static"), check_dir=False), name="static")
