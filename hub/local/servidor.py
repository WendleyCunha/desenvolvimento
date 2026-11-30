"""
servidor.py — SECRETÁRIO LOCAL (roda só no seu PC, sem internet)
─────────────────────────────────────────────────────────────────────────────
Mesma tela e mesmas regras do Secretário do hub; os dados ficam em ../dados/secretario.db.
Abra pelo Iniciar.bat — ele abre o navegador em http://127.0.0.1:8765
Só este computador acessa (o servidor escuta apenas em 127.0.0.1).
"""
from __future__ import annotations

import json
import os
import re
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

AQUI = Path(__file__).resolve().parent
os.chdir(AQUI)
sys.path.insert(0, str(AQUI))

import banco  # noqa: E402 — local: primeiro, cria as imitações do Google
import acesso  # noqa: E402
import governanca  # noqa: E402
import secretaria  # noqa: E402
import relatorios_publico  # noqa: E402

from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.responses import FileResponse, RedirectResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

PAGINA = AQUI / "modulos" / "secretaria.html"


def _esquema_da_pagina() -> dict:
    html = PAGINA.read_text(encoding="utf-8")
    m = re.search(r'<script type="application/json" id="hub-permissoes">(.*?)</script>', html, re.S)
    e = json.loads(m.group(1)) if m else {}
    esq = acesso.normalizar_esquema(e)
    esq["abas"] = governanca.abas_do("secretaria")
    esq["campos"] = {**esq["campos"], **{k: v for k, v in governanca.campos_do("secretaria").items() if k not in esq["campos"]}}
    return esq


ESQUEMA = _esquema_da_pagina()
acesso.obter_esquema = lambda slug: ESQUEMA if slug == "secretaria" else None

app = FastAPI(title="Secretário local", docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(acesso.router)
app.include_router(secretaria.router)
app.include_router(relatorios_publico.router)
app.mount("/static", StaticFiles(directory=str(AQUI / "static")), name="static")


@app.get("/")
def inicio():
    return FileResponse(PAGINA, headers={"Cache-Control": "no-cache"})


@app.get("/login")
def login():
    return RedirectResponse("/")


@app.post("/api/secretaria/dados/importar")
async def importar(request: Request):
    """Carrega o arquivo 'dados gerais' (baixado da nuvem ou daqui) e SUBSTITUI tudo deste PC."""
    d = await request.json()
    if not isinstance(d, dict) or d.get("formato") != secretaria.FORMATO_DADOS or not isinstance(d.get("colecoes"), dict):
        raise HTTPException(400, "Esse arquivo não é um .json de dados do Secretário.")
    # cópia de segurança do que havia antes, por via das dúvidas
    try:
        atual = secretaria.exportar_dados()
        if atual["colecoes"]:
            (banco.PASTA_DADOS / "backups").mkdir(parents=True, exist_ok=True)
            (banco.PASTA_DADOS / "backups" / f"antes-de-carregar-{time.strftime('%Y-%m-%d-%H%M%S')}.json").write_text(
                json.dumps(atual, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    n = banco.db().substituir_tudo(d["colecoes"])
    secretaria.esquecer_memoria()
    return {"ok": True, "registros": n}


def _porta_livre(p: int) -> int:
    for porta in range(p, p + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", porta)) != 0:
                return porta
    return p


if __name__ == "__main__":
    import uvicorn

    porta = _porta_livre(int(os.environ.get("SECRETARIO_PORTA", "8765")))
    url = f"http://127.0.0.1:{porta}/"
    print("\n  SECRETÁRIO LOCAL")
    print(f"  Abrindo {url}")
    print(f"  Dados em: {banco.ARQUIVO}")
    print("  Para fechar o sistema, feche esta janela.\n")
    if not os.environ.get("SECRETARIO_SEM_NAVEGADOR"):
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host="127.0.0.1", port=porta, log_level="warning")
