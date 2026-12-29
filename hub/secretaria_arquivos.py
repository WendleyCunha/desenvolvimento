"""
hub/secretaria_arquivos.py — ARQUIVOS da ficha do membro (Secretário)
─────────────────────────────────────────────────────────────────────────────
Hoje: a CARTA DE APRESENTAÇÃO RECEBIDA (texto colado e/ou arquivo — PDF, foto, DOCX, HTML, TXT…).

  • Até 5 MB por arquivo. O banco aceita ~1 MB por documento, então o arquivo é gravado em PARTES
    (secretaria_arquivos_partes/<id>_<n>); o resumo fica em secretaria_arquivos/<id> e na ficha (carta_arquivos).
  • CRIPTOGRAFADO (AES-256-GCM) antes de ir para o banco. A chave NÃO fica no banco: vem de SECRETARIA_CHAVE
    (recomendado) ou, sem ela, do HUB_SEGREDO do Render. Trocar a chave = os arquivos antigos não abrem mais.
  • Mesmo banco do Secretário (banco.db_teocracia): vai junto quando o Secretário muda de banco.
  • PDF e foto abrem na tela; o resto (DOCX, HTML…) só BAIXA — HTML nunca é aberto dentro do hub.
  • Ao subir PDF, DOCX, HTML ou TXT, o texto é lido para preencher o campo de texto (a pessoa confere e salva).
"""
from __future__ import annotations

import base64
import hashlib
import io
import os
import re
import uuid
import zipfile
from datetime import datetime
from html import unescape

from fastapi import HTTPException
from fastapi.responses import Response

import acesso
import banco

COL, COL_PARTES = "secretaria_arquivos", "secretaria_arquivos_partes"
MAX_BYTES = 5 * 1024 * 1024
PARTE = 900_000
MAX_POR_MEMBRO = 10
TIPOS = {   # extensão → tipo servido
    "pdf": "application/pdf", "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp",
    "gif": "image/gif", "heic": "image/heic", "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "odt": "application/vnd.oasis.opendocument.text",
    "rtf": "application/rtf", "txt": "text/plain", "html": "text/html", "htm": "text/html",
    "xls": "application/vnd.ms-excel", "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "eml": "message/rfc822", "msg": "application/vnd.ms-outlook",
}
ABRE_NA_TELA = {"application/pdf", "image/jpeg", "image/png", "image/webp", "image/gif"}


def _agora() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _db():
    return banco.db_teocracia()


def _chave() -> tuple[bytes | None, str]:
    """(chave AES-256, de onde veio). Sem SECRETARIA_CHAVE e sem HUB_SEGREDO fixo, não criptografa."""
    base, fonte = os.environ.get("SECRETARIA_CHAVE", "").strip(), "SECRETARIA_CHAVE"
    if not base:
        if getattr(acesso, "SEGREDO_TEMPORARIO", True):
            return None, ""
        base, fonte = acesso.SEGREDO, "HUB_SEGREDO"
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    k = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"secretaria-arquivos", info=b"v1").derive(base.encode())
    return k, fonte


def _impressao(k: bytes) -> str:
    return hashlib.sha256(b"rk:" + k).hexdigest()[:12]   # identifica a chave sem revelar nada


def extensao(nome: str) -> str:
    m = re.search(r"\.([A-Za-z0-9]{2,5})$", nome or "")
    return m.group(1).lower() if m else ""


def ler_texto(bruto: bytes, ext: str) -> str:
    """Texto do arquivo para preencher o campo (melhor esforço; nunca derruba o envio)."""
    try:
        if ext == "pdf":
            from pypdf import PdfReader
            return "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(bruto)).pages[:20]).strip()[:20000]
        if ext == "docx":
            with zipfile.ZipFile(io.BytesIO(bruto)) as z:
                xml = z.read("word/document.xml").decode("utf-8", "ignore")
            xml = re.sub(r"</w:p>", "\n", xml)
            xml = re.sub(r"<w:tab/>", "\t", xml)
            return unescape(re.sub(r"<[^>]+>", "", xml)).strip()[:20000]
        if ext in ("html", "htm"):
            t = bruto.decode("utf-8", "ignore")
            t = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", "", t)
            t = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</h\d>", "\n", t)
            return re.sub(r"\n{3,}", "\n\n", unescape(re.sub(r"<[^>]+>", "", t))).strip()[:20000]
        if ext == "txt":
            return bruto.decode("utf-8", "ignore").strip()[:20000]
    except Exception:  # noqa: BLE001
        return ""
    return ""


def salvar(dados_url: str, nome: str, membro: str, por: str) -> tuple[dict, str]:
    """Grava o arquivo (em partes, criptografado). Devolve (resumo para a ficha, texto lido)."""
    m = re.fullmatch(r"data:([^;,]*)(?:;[^,]*)?;base64,([A-Za-z0-9+/=\s]+)", str(dados_url or ""), re.S)
    if not m:
        raise HTTPException(400, "Arquivo inválido.")
    nome = re.sub(r"[\\/\r\n\"<>:|?*]+", "_", str(nome or "arquivo")).strip()[:100] or "arquivo"
    ext = extensao(nome)
    if ext not in TIPOS:
        raise HTTPException(415, "Tipo não aceito. Envie PDF, foto (JPG, PNG), DOCX, DOC, ODT, RTF, TXT, HTML, XLS(X) ou e-mail (EML/MSG).")
    try:
        bruto = base64.b64decode(re.sub(r"\s", "", m.group(2)), validate=True)
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "Arquivo inválido.")
    if not bruto:
        raise HTTPException(400, "Arquivo vazio.")
    if len(bruto) > MAX_BYTES:
        raise HTTPException(413, f"Arquivo grande demais (máximo {MAX_BYTES // (1024 * 1024)} MB).")
    texto = ler_texto(bruto, ext)
    k, fonte = _chave()
    nonce = b""
    gravar = bruto
    if k:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        nonce = os.urandom(12)
        gravar = AESGCM(k).encrypt(nonce, bruto, membro.encode())
    aid = uuid.uuid4().hex[:20]
    partes = [gravar[i:i + PARTE] for i in range(0, len(gravar), PARTE)]
    for i, pt in enumerate(partes):
        _db().collection(COL_PARTES).document(f"{aid}_{i}").set({"arquivo": aid, "n": i, "b": pt}, timeout=banco.TIMEOUT)
    meta = {"nome": nome, "tipo": TIPOS[ext], "tam": len(bruto), "partes": len(partes), "membro": membro, "uso": "carta_recebida",
            "em": _agora(), "por": por, "cripto": "aes-gcm" if k else "", "nonce": base64.b64encode(nonce).decode() if k else "",
            "chave": fonte, "chave_id": _impressao(k) if k else ""}
    _db().collection(COL).document(aid).set(meta, timeout=banco.TIMEOUT)
    return {"id": aid, "nome": nome, "tipo": TIPOS[ext], "tam": len(bruto), "em": meta["em"], "por": por, "cripto": bool(k)}, texto


def _meta(aid: str) -> dict:
    if not re.fullmatch(r"[0-9a-f]{20}", str(aid or "")):
        raise HTTPException(404, "Arquivo não encontrado.")
    snap = _db().collection(COL).document(aid).get(timeout=banco.TIMEOUT)
    if not snap.exists:
        raise HTTPException(404, "Arquivo não encontrado.")
    return snap.to_dict() or {}


def abrir(aid: str, membros_validos: set[str], baixar: bool = False) -> Response:
    """Devolve o arquivo. `membros_validos` = ids da pessoa (nome atual e antigos): o arquivo tem que ser dela."""
    meta = _meta(aid)
    if meta.get("membro") not in membros_validos:
        raise HTTPException(404, "Arquivo não encontrado.")
    dados = b"".join(((_db().collection(COL_PARTES).document(f"{aid}_{i}").get(timeout=banco.TIMEOUT).to_dict() or {}).get("b") or b"")
                     for i in range(int(meta.get("partes") or 0)))
    if meta.get("cripto"):
        k, _ = _chave()
        if not k or _impressao(k) != meta.get("chave_id"):
            raise HTTPException(409, "Este arquivo foi gravado com outra chave (SECRETARIA_CHAVE/HUB_SEGREDO mudou) e não abre mais.")
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        try:
            dados = AESGCM(k).decrypt(base64.b64decode(meta["nonce"]), dados, str(meta["membro"]).encode())
        except Exception:  # noqa: BLE001
            raise HTTPException(409, "Não consegui abrir o arquivo (dados corrompidos ou chave diferente).")
    tipo = meta.get("tipo") or "application/octet-stream"
    inline = tipo in ABRE_NA_TELA and not baixar
    nome = str(meta.get("nome") or "arquivo").replace('"', "")
    from urllib.parse import quote
    return Response(dados, media_type=tipo if inline else "application/octet-stream",
                    headers={"Content-Disposition": f"{'inline' if inline else 'attachment'}; filename=\"{nome.encode('ascii', 'ignore').decode() or 'arquivo'}\"; filename*=UTF-8''{quote(nome)}",
                             "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


def apagar(aids) -> int:
    """Apaga de vez (resumo + partes). Usado ao remover da ficha e ao apagar a ficha pela lixeira."""
    n = 0
    for aid in aids or []:
        try:
            meta = _meta(aid)
        except HTTPException:
            continue
        refs = [_db().collection(COL_PARTES).document(f"{aid}_{i}") for i in range(int(meta.get("partes") or 0))]
        refs.append(_db().collection(COL).document(aid))
        lote = _db().batch()
        for r in refs:
            lote.delete(r)
        lote.commit(timeout=banco.TIMEOUT)
        n += 1
    return n
