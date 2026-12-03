"""
hub/lila_migracao.py — leva a Lila para um banco (projeto Firebase) só dela, SEM PERDER NADA.

Como funciona (só administrador):
  GET  /api/admin/lila-banco            situação: banco novo configurado? ligado? andamento da cópia
  POST /api/admin/lila-banco/contar     conta os documentos de cada coleção nos dois bancos (quase não gasta cota)
  POST /api/admin/lila-banco/copiar     copia cada coleção lila_* do banco de sempre para o novo
                                        (mesmos ids; pula a coleção que já está completa; pode rodar de novo)

Nada é apagado nem movido: o banco de sempre continua com tudo (vira o backup).
A Lila só passa a usar o banco novo quando o Render tiver LILA_BANCO=novo — e volta
para o de sempre apagando essa variável.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime

from fastapi import APIRouter, HTTPException, Request

import acesso
import atelier
import banco

router = APIRouter()

EXTRAS = ["lila_config", "lila_fotos", "lila_instagram_eventos", "lila_acessos"]
_trava = threading.Lock()
ESTADO: dict = {"rodando": False, "fase": "parado", "inicio": "", "fim": "", "erro": "", "colecoes": {}, "contagem": {}}


def colecoes() -> list[str]:
    return sorted(set(atelier.COLS.values()) | set(EXTRAS))


def _agora() -> str:
    return datetime.now(atelier.FUSO).strftime("%d/%m %H:%M:%S")


def _contar(cli, nome: str) -> int:
    r = cli.collection(nome).count().get(timeout=60)
    return int(r[0][0].value)


def contar() -> dict:
    orig, novo = banco.db(), banco.db_lila_novo()
    out = {}
    for c in colecoes():
        out[c] = {"origem": _contar(orig, c), "novo": _contar(novo, c)}
    ESTADO["contagem"] = out
    return out


def _copiar_colecao(orig, novo, nome: str, info: dict):
    lote, tam, n = novo.batch(), 0, 0
    for d in orig.collection(nome).stream(timeout=600):
        dados = d.to_dict() or {}
        lote.set(novo.collection(nome).document(d.id), dados)
        n += 1
        tam += len(json.dumps(dados, default=str))
        if n % 400 == 0 or tam > 6_000_000:          # limite de um lote do Firestore: 500 docs / 10 MB
            lote.commit(timeout=120)
            lote, tam = novo.batch(), 0
        info["copiados"] = n
    if tam or n % 400:
        lote.commit(timeout=120)
    info["copiados"] = n


def _rodar(forcar: bool):
    try:
        orig, novo = banco.db(), banco.db_lila_novo()
        for c in colecoes():
            info = ESTADO["colecoes"].setdefault(c, {})
            info.update(fase="contando")
            o, d = _contar(orig, c), _contar(novo, c)
            info.update(origem=o, novo_antes=d)
            if o == d and not forcar:
                info.update(fase="já estava completa", copiados=0, novo=d)
                continue
            info.update(fase="copiando", copiados=0)
            _copiar_colecao(orig, novo, c, info)
            info.update(fase="conferindo", novo=_contar(novo, c))
            info["fase"] = "ok" if info["novo"] >= o else "DIFERENTE — conferir"
        ESTADO["fase"] = "terminou"
    except Exception as e:  # noqa: BLE001
        ESTADO["erro"] = f"{type(e).__name__}: {str(e)[:300]}"
        ESTADO["fase"] = "parou (pode rodar de novo: continua de onde precisa)"
        if banco.eh_cota(e):
            ESTADO["erro"] = "Cota diária do banco acabou no meio da cópia. Rode de novo depois que renovar (~5h)."
    finally:
        ESTADO["rodando"] = False
        ESTADO["fim"] = _agora()


MARCA = ("_migracao", "lila")


def migrar_na_troca():
    """Chamado por banco.db_lila() na 1ª vez com LILA_BANCO=novo: se o banco novo ainda não recebeu a cópia
    final, copia TUDO agora (sobrescrevendo pelo mesmo id) e marca como feito. O banco de sempre fica intacto."""
    novo = banco.db_lila_novo()
    if novo.collection(MARCA[0]).document(MARCA[1]).get(timeout=30).exists:
        return
    ESTADO.update(rodando=True, fase="cópia final na troca de banco", inicio=_agora(), fim="", erro="", colecoes={})
    _rodar(True)
    if ESTADO.get("erro"):
        raise banco.SemBanco("A Lila está mudando de banco e a cópia não terminou (" + ESTADO["erro"][:120] + "). Tente em alguns minutos.")
    falhas = [c for c, i in ESTADO["colecoes"].items() if str(i.get("fase", "")).startswith("DIFERENTE")]
    if falhas:
        raise banco.SemBanco("A cópia da Lila não conferiu em: " + ", ".join(falhas) + ". Nada foi trocado de verdade — avise o administrador.")
    novo.collection(MARCA[0]).document(MARCA[1]).set({"feito_em": _agora(), "colecoes": ESTADO["colecoes"]}, timeout=60)


banco._lila["gancho"] = migrar_na_troca


def _exigir(request: Request):
    acesso.exigir_admin(request)
    if not banco.lila_tem_banco():
        raise HTTPException(409, "Falta a chave do banco novo da Lila no Render (FIRESTORE_CREDS_LILA).")


@router.get("/api/admin/lila-banco")
def situacao(request: Request):
    acesso.exigir_admin(request)
    return {"banco_novo_configurado": banco.lila_tem_banco(), "projeto_novo": banco.projeto_extra("FIRESTORE_CREDS_LILA"),
            "lila_usando_banco_novo": banco.lila_no_banco_novo(), **ESTADO, "lista_colecoes": colecoes(), "chave": _diag_chave()}


def _diag_chave() -> dict:
    """Só o formato da chave colada no Render (nunca o conteúdo): ajuda a achar erro de colagem."""
    import os
    b = os.environ.get("FIRESTORE_CREDS_LILA", "").strip()
    return {"tamanho": len(b), "comeca_com_chave": b[:1] == "{", "termina_com_chave": b[-1:] == "}",
            "parece_nome_de_arquivo": b.lower().endswith(".json") and len(b) < 200, "tem_private_key": "private_key" in b,
            "valida": bool(banco.projeto_extra("FIRESTORE_CREDS_LILA"))}


@router.post("/api/admin/lila-banco/contar")
def rota_contar(request: Request):
    _exigir(request)
    return {"contagem": contar()}


@router.post("/api/admin/lila-banco/copiar")
async def rota_copiar(request: Request):
    _exigir(request)
    try:
        corpo = await request.json()
    except Exception:  # noqa: BLE001
        corpo = {}
    if banco.lila_no_banco_novo():
        raise HTTPException(409, "A Lila já está usando o banco novo — copiar agora sobrescreveria dados novos com antigos.")
    with _trava:
        if ESTADO["rodando"]:
            raise HTTPException(409, "A cópia já está rodando.")
        ESTADO.update(rodando=True, fase="copiando", inicio=_agora(), fim="", erro="", colecoes={})
    threading.Thread(target=_rodar, args=(bool(corpo.get("forcar")),), daemon=True, name="copia-lila").start()
    return {"ok": True}
