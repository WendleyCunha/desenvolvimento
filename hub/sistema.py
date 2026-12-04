"""
hub/sistema.py — DESPERTAR (o DEV e o PQI se acordam) + PAINEL DO SISTEMA (Render e Firebase)
─────────────────────────────────────────────────────────────────────────────
No plano Free o Render dorme o serviço após 15 min sem visita. Aqui o DEV visita o PQI e o PQI
visita o DEV a cada N minutos (padrão 13), só dentro do horário configurado. Fora dele, dormem.

  • /ping                       público, leve, sem banco. Devolve a configuração (o PQI segue ela).
  • /api/super/sistema          painel (só super administrador): despertar, horas, Render, Firebase.
  • PUT /api/super/sistema/despertar          liga/desliga e muda dias/horário/intervalo.
  • PUT /api/super/sistema/render/{svc}/env/{chave}   troca uma variável do Render.
  • POST /api/super/sistema/render/{svc}/reiniciar     novo deploy (aplica as variáveis).

Chaves (só no Render, nunca no GitHub):
  RENDER_API_KEY   → Render → Account Settings → API Keys.  Sem ela, o painel mostra só o despertar.
  Firebase         → as mesmas FIRESTORE_CREDS*; a service account precisa do papel "Monitoring Viewer".
"""
from __future__ import annotations

import datetime as dt
import os
import threading
import time
import urllib.parse

import httpx
from fastapi import APIRouter, HTTPException, Request

import banco
from acesso import exigir_super

router = APIRouter()

BRT = dt.timezone(dt.timedelta(hours=-3))      # Brasília (sem horário de verão)
PADRAO = {"ligado": True, "dias": [0, 1, 2, 3, 4, 5], "inicio": "08:00", "fim": "18:00", "intervalo": 13,
          "pqi_url": "https://pqi-c2tu.onrender.com"}
BATIDA_MIN = 5                                   # de quanto em quanto tempo conto "estou acordado"
LIMITE_HORAS = 750                               # horas grátis por mês no Render (todos os serviços somados)

_cfg = {"v": dict(PADRAO), "em": 0.0}
_estado = {"ultimo_ping": "", "ultimo_ok": None, "ultimo_erro": "", "pqi": {}, "pqi_em": "", "iniciado": False}
_uso = {"mes": "", "min": None}
_cache: dict = {}


# ─── configuração (núcleo: hub_sistema/despertar) ─────────────────────────────
def _ref(doc: str):
    return banco.db_global().collection("hub_sistema").document(doc)


def config(forcar: bool = False) -> dict:
    if forcar or time.time() - _cfg["em"] > 300:
        try:
            s = _ref("despertar").get(timeout=10)
            _cfg["v"] = {**PADRAO, **((s.to_dict() or {}) if s.exists else {})}
        except Exception:  # noqa: BLE001
            pass
        _cfg["em"] = time.time()
    return dict(_cfg["v"])


def _hm(s: str) -> int:
    h, m = (str(s or "0:0") + ":0").split(":")[:2]
    return max(0, min(24 * 60, int(h) * 60 + int(m)))


def no_horario(c: dict, agora: dt.datetime | None = None) -> bool:
    """Dentro do dia e do horário escolhidos (horário de Brasília)?"""
    a = (agora or dt.datetime.now(BRT)).astimezone(BRT)
    if not c.get("ligado") or a.weekday() not in (c.get("dias") or []):
        return False
    m, ini, fim = a.hour * 60 + a.minute, _hm(c.get("inicio")), _hm(c.get("fim"))
    return ini <= m < fim if ini <= fim else (m >= ini or m < fim)


def _validar(c: dict) -> dict:
    novo = config(forcar=True)
    if "ligado" in c:
        novo["ligado"] = bool(c["ligado"])
    if "dias" in c:
        novo["dias"] = sorted({int(d) for d in c["dias"] if 0 <= int(d) <= 6})
    for k in ("inicio", "fim"):
        if k in c:
            v = str(c[k]).strip()[:5]
            _hm(v)
            novo[k] = v
    if "intervalo" in c:
        novo["intervalo"] = max(5, min(14, int(c["intervalo"])))
    if "pqi_url" in c:
        u = str(c["pqi_url"]).strip().rstrip("/")
        if u and not u.startswith("https://"):
            raise HTTPException(400, "O endereço do PQI precisa começar com https://")
        novo["pqi_url"] = u
    return novo


def _cfg_curta(c: dict) -> dict:
    return {k: c[k] for k in ("ligado", "dias", "inicio", "fim", "intervalo")}


# ─── horas acordado (núcleo: hub_sistema/uso_AAAA-MM) ─────────────────────────
def _mes() -> str:
    return dt.datetime.now(BRT).strftime("%Y-%m")


def uso_min() -> int:
    m = _mes()
    if _uso["mes"] != m or _uso["min"] is None:
        try:
            s = _ref("uso_" + m).get(timeout=10)
            _uso.update(mes=m, min=int(((s.to_dict() or {}) if s.exists else {}).get("dev", 0)))
        except Exception:  # noqa: BLE001
            return int(_uso["min"] or 0)
    return int(_uso["min"])


def _bater():
    from google.cloud import firestore
    m = _mes()
    uso_min()
    _ref("uso_" + m).set({"dev": firestore.Increment(BATIDA_MIN), "atualizado_em": dt.datetime.now(dt.timezone.utc).isoformat()}, merge=True)
    _uso.update(mes=m, min=int(_uso["min"] or 0) + BATIDA_MIN)


# ─── o laço (só roda no Render) ───────────────────────────────────────────────
def pingar_pqi(c: dict | None = None, fb: bool = False) -> bool:
    c = c or config()
    if not c.get("pqi_url"):
        return False
    q = urllib.parse.urlencode({"de": "dev", "l": int(bool(c["ligado"])), "d": "".join(map(str, c["dias"])),
                                "i": c["inicio"], "f": c["fim"], "n": c["intervalo"], **({"fb": 1} if fb else {})})
    _estado["ultimo_ping"] = dt.datetime.now(BRT).isoformat(timespec="minutes")
    try:
        r = httpx.get(f"{c['pqi_url']}/ping?{q}", timeout=60)
        ok = r.status_code == 200
        if ok:
            try:
                _estado["pqi"] = r.json()
                _estado["pqi_em"] = _estado["ultimo_ping"]
            except ValueError:
                pass
        _estado.update(ultimo_ok=ok, ultimo_erro="" if ok else f"HTTP {r.status_code}")
        return ok
    except Exception as e:  # noqa: BLE001
        _estado.update(ultimo_ok=False, ultimo_erro=f"{type(e).__name__}: {str(e)[:120]}")
        return False


def _laco():
    prox_ping, prox_batida = 0.0, time.time() + 60
    while True:
        try:
            agora = time.time()
            c = config()
            if agora >= prox_batida:
                prox_batida = agora + BATIDA_MIN * 60
                try:
                    _bater()
                except Exception:  # noqa: BLE001
                    pass
            if no_horario(c) and agora >= prox_ping:
                pingar_pqi(c)
                prox_ping = agora + int(c["intervalo"]) * 60
        except Exception:  # noqa: BLE001
            pass
        time.sleep(30)


def iniciar():
    if _estado["iniciado"] or not (os.environ.get("RENDER") or os.environ.get("DESPERTAR_LOCAL")):
        return
    _estado["iniciado"] = True
    threading.Thread(target=_laco, daemon=True, name="despertar").start()


@router.get("/ping", include_in_schema=False)
def ping():
    """Público e leve: não lê o banco (a configuração fica na memória, relida a cada 5 min pelo laço)."""
    return {"ok": True, "s": "dev", "cfg": _cfg_curta(_cfg["v"]), "uso_min": _uso["min"], "mes": _uso["mes"]}


# ─── Render (RENDER_API_KEY) ──────────────────────────────────────────────────
RENDER = "https://api.render.com/v1"


def _render(metodo: str, caminho: str, **kw):
    chave = os.environ.get("RENDER_API_KEY", "").strip()
    if not chave:
        raise HTTPException(400, "Falta a variável RENDER_API_KEY no Render (serviço wendleyservice).")
    r = httpx.request(metodo, RENDER + caminho, headers={"Authorization": f"Bearer {chave}", "Accept": "application/json"}, timeout=25, **kw)
    if r.status_code == 401:
        raise HTTPException(400, "A RENDER_API_KEY foi recusada pelo Render (apagada ou digitada errada).")
    if r.status_code >= 400:
        raise HTTPException(502, f"Render respondeu {r.status_code}: {r.text[:200]}")
    return r.json() if r.content else {}


def _mascarar(v: str) -> str:
    v = str(v or "")
    if not v:
        return "(vazia)"
    if v.lstrip().startswith("{"):
        return f"{{ JSON · {len(v) / 1024:.1f} KB }}"
    if len(v) <= 8:
        return v if v.lower() in ("true", "false", "novo", "1", "0", "sim", "nao") else "•" * len(v)
    return v[:3] + "•" * 6 + f" ({len(v)} caracteres)"


def _render_painel() -> dict:
    if not os.environ.get("RENDER_API_KEY", "").strip():
        return {"configurado": False}
    if _cache.get("render") and time.time() - _cache["render"][0] < 60:
        return _cache["render"][1]
    lista = []
    for item in _render("GET", "/services?limit=50"):
        s = item.get("service", item)
        sd = s.get("serviceDetails") or {}
        svc = {"id": s.get("id"), "nome": s.get("name"), "tipo": s.get("type"), "suspenso": s.get("suspended"),
               "url": sd.get("url", ""), "plano": sd.get("plan", ""), "regiao": sd.get("region", ""),
               "atualizado": s.get("updatedAt", ""), "deploy": {}, "env": []}
        try:
            d = (_render("GET", f"/services/{svc['id']}/deploys?limit=1") or [{}])[0]
            d = d.get("deploy", d)
            svc["deploy"] = {"status": d.get("status", ""), "fim": d.get("finishedAt") or d.get("updatedAt") or "",
                             "commit": ((d.get("commit") or {}).get("message") or "").split("\n")[0][:90]}
        except HTTPException:
            pass
        try:
            for e in _render("GET", f"/services/{svc['id']}/env-vars?limit=100"):
                e = e.get("envVar", e)
                svc["env"].append({"chave": e.get("key"), "valor": _mascarar(e.get("value"))})
            svc["env"].sort(key=lambda x: x["chave"] or "")
        except HTTPException:
            pass
        lista.append(svc)
    lista.sort(key=lambda x: (x["nome"] or "").lower() not in ("wendleyservice", "pqi"))
    res = {"configurado": True, "servicos": lista}
    _cache["render"] = (time.time(), res)
    return res


# ─── Firebase (Cloud Monitoring — papel "Monitoring Viewer") ─────────────────
FB_LIMITES = {"leituras": 50000, "gravacoes": 20000, "exclusoes": 20000}
FB_METRICAS = {"leituras": "read_count", "gravacoes": "write_count", "exclusoes": "delete_count"}
FB_BANCOS = [("FIRESTORE_CREDS", "DEV · banco principal"), ("FIRESTORE_CREDS_NUCLEO", "DEV · núcleo (login, menu)"),
             ("FIRESTORE_CREDS_LILA", "Lila"), ("FIRESTORE_CREDS_TEOCRACIA", "Passagens + Secretário")]


def _dia_pacifico() -> tuple[str, str]:
    """A cota grátis do Firestore zera à meia-noite do Pacífico (≈ 4h/5h em Brasília)."""
    agora = dt.datetime.now(dt.timezone.utc)
    pac = agora.astimezone(dt.timezone(dt.timedelta(hours=-8)))
    ini = pac.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(dt.timezone.utc)
    f = "%Y-%m-%dT%H:%M:%SZ"
    return ini.strftime(f), agora.strftime(f)


def uso_firestore(info: dict) -> dict:
    """Leituras/gravações/exclusões de hoje no projeto da chave (soma de todos os bancos do projeto)."""
    from google.auth.transport.requests import Request as GReq
    from google.oauth2 import service_account
    cred = service_account.Credentials.from_service_account_info(info, scopes=["https://www.googleapis.com/auth/monitoring.read"])
    cred.refresh(GReq())
    proj = info["project_id"]
    ini, fim = _dia_pacifico()
    seg = max(60, int((dt.datetime.strptime(fim, "%Y-%m-%dT%H:%M:%SZ") - dt.datetime.strptime(ini, "%Y-%m-%dT%H:%M:%SZ")).total_seconds()))
    out = {"projeto": proj}
    for nome, met in FB_METRICAS.items():
        r = httpx.get(f"https://monitoring.googleapis.com/v3/projects/{proj}/timeSeries", timeout=20,
                      headers={"Authorization": f"Bearer {cred.token}"},
                      params={"filter": f'metric.type="firestore.googleapis.com/document/{met}"',
                              "interval.startTime": ini, "interval.endTime": fim,
                              "aggregation.alignmentPeriod": f"{seg}s", "aggregation.perSeriesAligner": "ALIGN_SUM",
                              "aggregation.crossSeriesReducer": "REDUCE_SUM"})
        if r.status_code == 403:
            _cache["fb_detalhe"] = r.text[:400]
            raise PermissionError("faturamento" if "billing" in r.text.lower() else "api_desligada" if "SERVICE_DISABLED" in r.text or "has not been used" in r.text else "permissao")
        r.raise_for_status()
        total = 0
        for serie in r.json().get("timeSeries", []):
            for p in serie.get("points", []):
                v = p.get("value", {})
                total += int(v.get("int64Value") or v.get("doubleValue") or 0)
        out[nome] = total
    return out


def _firebase_painel(novo: bool = False) -> list:
    if not novo and _cache.get("fb") and time.time() - _cache["fb"][0] < 600:
        return _cache["fb"][1]
    vistos, res = set(), []
    for var, rotulo in FB_BANCOS:
        bruto = os.environ.get(var, "").strip()
        if not bruto:
            continue
        try:
            info = banco.ler_credenciais(bruto)
        except Exception:  # noqa: BLE001
            continue
        if info.get("project_id") in vistos:
            continue
        vistos.add(info.get("project_id"))
        try:
            res.append({"rotulo": rotulo, **uso_firestore(info)})
        except PermissionError as e:
            res.append({"rotulo": rotulo, "projeto": info.get("project_id"), "erro": str(e),
                        "conta": info.get("client_email", "")})
        except Exception as e:  # noqa: BLE001
            res.append({"rotulo": rotulo, "projeto": info.get("project_id"), "erro": f"{type(e).__name__}: {str(e)[:120]}"})
    _cache["fb"] = (time.time(), res)
    return res


# ─── painel ───────────────────────────────────────────────────────────────────
@router.get("/api/super/sistema")
def painel(request: Request, render: int = 1, novo: int = 0):
    exigir_super(request)
    c = config(forcar=True)
    if (novo or not _estado["pqi"]) and c.get("pqi_url"):
        pingar_pqi(c, fb=bool(novo))                       # sem notícia do PQI ainda: pergunta agora
    pqi = _estado["pqi"] or {}
    r = {"despertar": {**c, "agora_no_horario": no_horario(c), "rodando": _estado["iniciado"],
                       "ultimo_ping": _estado["ultimo_ping"], "ultimo_ok": _estado["ultimo_ok"], "ultimo_erro": _estado["ultimo_erro"]},
         "horas": {"mes": _mes(), "limite": LIMITE_HORAS, "dev": round(uso_min() / 60, 1),
                   "pqi": round(int(pqi.get("uso_min") or 0) / 60, 1) if pqi.get("mes") == _mes() else None,
                   "pqi_em": _estado["pqi_em"]},
         "firebase": [], "firebase_pqi": pqi.get("firebase"), "firebase_limites": FB_LIMITES, "render": {"configurado": False}}
    try:
        r["firebase"] = _firebase_painel(bool(novo))
        if _cache.get("fb_detalhe"):
            r["firebase_detalhe"] = _cache["fb_detalhe"]
    except Exception as e:  # noqa: BLE001
        r["firebase_erro"] = str(e)[:200]
    if render:
        try:
            r["render"] = _render_painel()
        except HTTPException as e:
            r["render"] = {"configurado": True, "erro": e.detail}
    return r


@router.put("/api/super/sistema/despertar")
async def salvar_despertar(request: Request):
    exigir_super(request)
    novo = _validar(await request.json())
    _ref("despertar").set(novo, timeout=20)
    _cfg.update(v=novo, em=time.time())
    threading.Thread(target=pingar_pqi, args=(novo,), daemon=True).start()   # o PQI fica sabendo na hora
    return {"ok": True, "despertar": {**novo, "agora_no_horario": no_horario(novo)}}


@router.put("/api/super/sistema/render/{svc}/env/{chave}")
async def trocar_env(svc: str, chave: str, request: Request):
    exigir_super(request)
    valor = str((await request.json()).get("valor", ""))
    if not valor.strip():
        raise HTTPException(400, "Valor vazio. Para apagar uma variável, use o painel do Render.")
    _render("PUT", f"/services/{svc}/env-vars/{urllib.parse.quote(chave)}", json={"value": valor})
    _cache.pop("render", None)
    return {"ok": True}


@router.post("/api/super/sistema/render/{svc}/reiniciar")
def reiniciar(svc: str, request: Request):
    exigir_super(request)
    d = _render("POST", f"/services/{svc}/deploys", json={"clearCache": "do_not_clear"})
    _cache.pop("render", None)
    return {"ok": True, "deploy": (d.get("deploy", d) or {}).get("id", "")}


