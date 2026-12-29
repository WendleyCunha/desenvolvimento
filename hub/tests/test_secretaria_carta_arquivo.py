"""Carta de apresentação recebida: além do texto, ARQUIVOS (PDF, foto, DOCX, HTML…), em partes e criptografados."""
import base64
import io
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_empresas as T  # noqa: E402
from test_empresas import entrar, hub  # noqa: E402,F401  (fixture)


def _durl(tipo, bruto):
    return f"data:{tipo};base64," + base64.b64encode(bruto).decode()


def _docx(texto):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("word/document.xml", f'<w:document><w:body><w:p><w:r><w:t>{texto}</w:t></w:r></w:p></w:body></w:document>')
    return b.getvalue()


def test_arquivo_da_carta_sobe_abre_baixa_e_some(hub, monkeypatch):
    import acesso
    import secretaria
    import secretaria_arquivos as SA
    monkeypatch.setattr(acesso, "SEGREDO_TEMPORARIO", False)
    monkeypatch.setattr(acesso, "SEGREDO", "segredo-de-teste")
    c = entrar(hub(), "chefe", "senha-forte")
    T.DB[(secretaria.COL_MEMBROS, "Joana Recebida")] = {"nome_oficial": "Joana Recebida", "categoria": "PUBLICADOR"}
    secretaria.BASE.membros = None
    url = "/api/secretaria/membros/Joana%20Recebida/carta-arquivo"
    # DOCX: guarda e devolve o texto para o campo
    r = c.post(url, json={"nome": "carta joana.docx", "dados": _durl("application/octet-stream", _docx("Apresentamos a irmã Joana"))})
    assert r.status_code == 200, r.text
    assert "Apresentamos a irmã Joana" in r.json()["texto"] and r.json()["arquivo"]["cripto"]
    # arquivo GRANDE (2,5 MB) vai em partes; no banco fica cifrado (não é o original)
    grande = b"%PDF-1.4\n" + bytes(range(256)) * 10000
    r = c.post(url, json={"nome": "carta.pdf", "dados": _durl("application/pdf", grande)})
    assert r.status_code == 200, r.text
    aid = r.json()["arquivo"]["id"]
    partes = [v for (col, k), v in T.DB.items() if col == SA.COL_PARTES and k.startswith(aid)]
    assert len(partes) == 3 and b"".join(p["b"] for p in sorted(partes, key=lambda x: x["n"])) != grande
    ficha = T.DB[(secretaria.COL_MEMBROS, "Joana Recebida")]
    assert [a["nome"] for a in ficha["carta_arquivos"]] == ["carta joana.docx", "carta.pdf"]
    # abre na tela (PDF) e baixa igual ao original
    r = c.get(f"{url}/{aid}")
    assert r.status_code == 200 and r.content == grande and r.headers["content-disposition"].startswith("inline")
    assert c.get(f"{url}/{aid}?baixar=1").headers["content-disposition"].startswith("attachment")
    # HTML nunca abre dentro do hub
    r = c.post(url, json={"nome": "carta.html", "dados": _durl("text/html", b"<p>Querida <b>Joana</b></p><script>alert(1)</script>")})
    hid = r.json()["arquivo"]["id"]
    assert "Querida Joana" in r.json()["texto"] and "alert" not in r.json()["texto"]
    h = c.get(f"{url}/{hid}")
    assert h.headers["content-disposition"].startswith("attachment") and h.headers["content-type"] == "application/octet-stream"
    # limites
    assert c.post(url, json={"nome": "virus.exe", "dados": _durl("application/octet-stream", b"MZ")}).status_code == 415
    assert c.post(url, json={"nome": "enorme.pdf", "dados": _durl("application/pdf", b"0" * (5 * 1024 * 1024 + 1))}).status_code == 413
    # chave trocada: avisa em vez de entregar lixo
    monkeypatch.setenv("SECRETARIA_CHAVE", "outra-chave")
    assert c.get(f"{url}/{aid}").status_code == 409
    monkeypatch.delenv("SECRETARIA_CHAVE")
    # aparece na saída da ficha e some se a carta for oculta
    base = c.get("/api/secretaria/base").json()
    assert len(next(m for m in base["membros"] if m["id"] == "Joana Recebida")["carta_arquivos"]) == 3
    # remover apaga do banco (resumo + partes)
    r = c.delete(f"{url}/{aid}")
    assert r.status_code == 200 and len(r.json()["arquivos"]) == 2
    assert not [k for (col, k) in T.DB if col in (SA.COL, SA.COL_PARTES) and k.startswith(aid)]
    assert c.get(f"{url}/{aid}").status_code == 404
    # renomear a pessoa: os arquivos continuam abrindo
    r = c.put("/api/secretaria/membros/Joana%20Recebida", json={"nome_oficial": "Joana Recebida Silva"})
    assert r.status_code == 200, r.text
    assert c.get(f"/api/secretaria/membros/Joana%20Recebida%20Silva/carta-arquivo/{hid}").status_code == 200
