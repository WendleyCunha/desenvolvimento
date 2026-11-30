"""
acesso.py — VERSÃO LOCAL: sem login. Quem abre o programa no PC é o administrador.
Só o que o Secretário usa do acesso.py do hub.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from pathlib import Path
from typing import Callable

from fastapi import APIRouter, Request
from fastapi.responses import Response

import banco

router = APIRouter()
USUARIO = {"login": "local", "nome": "Secretário (local)", "admin": True, "ativo": True, "empresa": banco.PRINCIPAL}

# segredo dos passes do app (gravado na pasta de dados, fica igual entre aberturas)
_arq_seg = banco.PASTA_DADOS / "segredo.txt"
try:
    banco.PASTA_DADOS.mkdir(parents=True, exist_ok=True)
    SEGREDO = _arq_seg.read_text(encoding="utf-8").strip() if _arq_seg.exists() else ""
    if not SEGREDO:
        SEGREDO = secrets.token_hex(32)
        _arq_seg.write_text(SEGREDO, encoding="utf-8")
except OSError:
    SEGREDO = secrets.token_hex(32)

obter_esquema: Callable[[str], dict | None] = lambda slug: None


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _assinar(texto: str) -> str:
    return hmac.new(SEGREDO.encode(), texto.encode(), hashlib.sha256).hexdigest()


def eh_super(u) -> bool:
    return True


def empresa_de(u) -> str:
    return banco.PRINCIPAL


def exigir_usuario(request: Request) -> dict:
    return USUARIO


def exigir_admin(request: Request) -> dict:
    return USUARIO


def publico(u: dict) -> dict:
    return {"login": u.get("login"), "nome": u.get("nome"), "admin": True, "ativo": True, "super": True,
            "empresa": banco.PRINCIPAL, "fabrica": False, "modulos": {}, "criado_em": "", "atualizado_em": ""}


def normalizar_esquema(e: dict | None) -> dict:
    e = e or {}
    acoes = dict(e.get("acoes") or {})
    acoes.setdefault("acessar", "Abrir o módulo")
    acoes = {"acessar": acoes.pop("acessar"), **acoes}
    return {"acoes": acoes, "campos": dict(e.get("campos") or {}), "abas": dict(e.get("abas") or {}),
            "regras": dict(e.get("regras") or {}), "padroes": dict(e.get("padroes") or {})}


def permissoes(u: dict, slug: str, esquema: dict) -> dict:
    abas = list((esquema.get("abas") or {}).keys())
    return {"acoes": {a: True for a in esquema["acoes"]}, "campos": {c: "editar" for c in esquema["campos"]},
            "campos_nivel": {c: "excluir" for c in esquema["campos"]}, "abas": {a: "excluir" for a in abas}}


class _Empresas:
    def obter(self, eid):
        return {"id": eid, "nome": "Congregação"}


EMPRESAS = _Empresas()


def manifesto_publico(arquivo: Path, raiz: str) -> Response:
    return Response(arquivo.read_text(encoding="utf-8"), media_type="application/manifest+json")


# ── o que a tela (aurora.js) pede ──
_PREF = banco.PASTA_DADOS / "preferencias.json"


def _prefs() -> dict:
    try:
        return json.loads(_PREF.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


@router.get("/api/eu")
def eu(request: Request, modulo: str = ""):
    saida = {"usuario": publico(USUARIO), "preferencias": _prefs(), "banco": True,
             "empresa": {"id": banco.PRINCIPAL, "nome": "Local", "base": ""}}
    if modulo:
        esq = obter_esquema(modulo)
        if esq:
            saida["esquema"] = esq
            saida["perm"] = permissoes(USUARIO, modulo, esq)
    return saida


@router.put("/api/eu/preferencias")
async def eu_preferencias(request: Request):
    p = {**_prefs(), **(await request.json() or {})}
    try:
        _PREF.write_text(json.dumps(p, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return {"ok": True, "preferencias": p}
