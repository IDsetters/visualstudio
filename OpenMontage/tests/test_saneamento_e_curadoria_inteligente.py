"""Testes offline do saneamento (Frente 3) e da curadoria inteligente (Frente 4).

Nenhuma chamada de rede e nenhuma operação no Notion: a auditoria de visão é
um fake injetado e o publisher usa um cliente httpx falso, como nos testes
existentes de test_editorial_pipeline.py.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from PIL import Image

import aesthetics_pipeline as editorial
import saneamento
from curadoria_editorial import curadoria_inteligente


def _png(caminho: Path) -> None:
    Image.new("RGB", (24, 24), "blue").save(caminho)


def _primeiras_duas_esteticas() -> tuple[dict, dict]:
    catalogo = saneamento.catalogo_por_slug()
    assert catalogo, "a taxonomia precisa carregar para os testes de saneamento"
    ordenadas = sorted(catalogo.values(), key=lambda entrada: int(entrada["numero"]))
    return ordenadas[0], ordenadas[1]


def test_nome_denuncia_estetica_de_outra_pasta():
    catalogo = saneamento.catalogo_por_slug()
    origem, destino = _primeiras_duas_esteticas()
    slug_destino = editorial.normalize_name(destino["nome"])
    nome, confianca, motivo = saneamento.detectar_estetica_pelo_nome(f"{slug_destino}-hero-2026", origem["nome"], catalogo)
    assert nome == destino["nome"], motivo
    assert confianca >= 0.75
    # Arquivos com o nome da PRÓPRIA estética nunca são sinalizados.
    nome_proprio, _, _ = saneamento.detectar_estetica_pelo_nome(
        f"029{slug_destino} 1 IMG-HERO", destino["nome"], catalogo
    )
    assert nome_proprio is None


def test_plano_e_movimento_sao_reversiveis(tmp_path: Path):
    origem, destino = _primeiras_duas_esteticas()
    pasta_origem = tmp_path / origem["nome"]
    pasta_destino = tmp_path / destino["nome"]
    pasta_origem.mkdir()
    pasta_destino.mkdir()
    slug_destino = editorial.normalize_name(destino["nome"])
    arquivo = pasta_origem / f"{slug_destino}-hero.png"
    _png(arquivo)

    plano = asyncio.run(saneamento.plano_saneamento(tmp_path))
    assert plano["total_movimentos"] == 1

    resultado = asyncio.run(saneamento.aplicar_saneamento(tmp_path, plano=plano))
    assert resultado["movidos"] == 1
    assert not arquivo.exists()
    movido = pasta_destino / arquivo.name
    assert movido.is_file()
    assert (pasta_origem / saneamento.LOG_MOVER).is_file()

    reversao = asyncio.run(saneamento.reverter_saneamento(tmp_path))
    assert reversao["revertidos"] == 1
    assert arquivo.is_file()
    assert not movido.exists()


def test_arquivo_corrompido_e_reportado_mas_nao_movido(tmp_path: Path):
    origem, _ = _primeiras_duas_esteticas()
    pasta = tmp_path / origem["nome"]
    pasta.mkdir()
    zero = pasta / "hf_quebrado.png"
    zero.write_bytes(b"")
    plano = asyncio.run(saneamento.plano_saneamento(tmp_path))
    entrada = next(item for item in plano["esteticas"] if item["estetica"] == origem["nome"])
    assert entrada["corrompidos"], "zero bytes precisa aparecer como corrompido"
    assert plano["total_movimentos"] == 0
    assert zero.is_file()

def test_curadoria_inteligente_preenche_slot_a_partir_da_ex_final(tmp_path: Path):
    origem, _ = _primeiras_duas_esteticas()
    nome = origem["nome"]
    pasta = tmp_path / nome
    final = editorial.final_folder(pasta, nome)
    final.mkdir(parents=True)
    ex_final = pasta / "_ex-FINAL (nao escolhidas)"
    ex_final.mkdir()
    _png(ex_final / "melhor-candidata-da-ex-final.png")

    chamadas: list[list[str]] = []

    async def audit(caminho, slots_disponiveis, criterio):
        chamadas.append([slot["slot_name"] for slot in slots_disponiveis])
        slot = slots_disponiveis[0]
        return {"aprovado": True, "confianca": 0.95, "slot_index": slot["index"], "motivo": "teste"}

    report = asyncio.run(curadoria_inteligente(str(tmp_path), nome, "teste", 10, audit, incluir_ex_final=True))
    assert any("melhor-candidata-da-ex-final" in item["arquivo"] for item in report["auditoria"])
    assert report["slots_preenchidos"] >= 1
    # A original da _ex-FINAL continua intacta (nada é apagado) e o FINAL ganhou
    # uma cópia com nome SEO.
    assert (ex_final / "melhor-candidata-da-ex-final.png").is_file()
    assert any("aesthetic title fashion art poster" in arquivo.name for arquivo in final.iterdir())


def test_curadoria_inteligente_substitui_arquivando_em_ex_final(tmp_path: Path):
    origem, _ = _primeiras_duas_esteticas()
    nome = origem["nome"]
    pasta = tmp_path / nome
    final = editorial.final_folder(pasta, nome)
    final.mkdir(parents=True)
    slots = editorial.build_slots(nome)
    hero_antigo = final / f"{slots[1]['nome_seo']}.png"
    Image.new("RGB", (24, 24), "blue").save(hero_antigo)
    ex_final = pasta / "_ex-FINAL (nao escolhidas)"
    ex_final.mkdir()
    nova = ex_final / "nova-hero.png"
    Image.new("RGB", (24, 24), "red").save(nova)

    async def audit(caminho, slots_disponiveis, criterio):
        # Só aprova para o slot IMG-HERO (índice 1).
        slot = next(s for s in slots_disponiveis if s["slot_name"] == "IMG-HERO")
        return {"aprovado": True, "confianca": 0.97, "slot_index": slot["index"], "motivo": "melhor que a atual"}

    report = asyncio.run(curadoria_inteligente(str(tmp_path), nome, "teste", 10, audit, modo="substituir"))
    assert report["movimentos_para_ex_final"], "a escolha antiga precisa ser arquivada"
    # O nome SEO do slot é determinístico: a nova escolha ocupa o mesmo caminho,
    # e a escolha ANTIGA (azul) é a que fica arquivada em _ex-FINAL.
    arquivada = ex_final / hero_antigo.name
    assert arquivada.is_file()
    with Image.open(arquivada) as img:
        assert img.convert("RGB").getpixel((0, 0)) == (0, 0, 255), "a escolha ANTIGA é a arquivada"
    with Image.open(hero_antigo) as img:
        assert img.convert("RGB").getpixel((0, 0)) == (255, 0, 0), "a NOVA escolha ocupa o slot"
    assert nova.is_file(), "a candidata original da _ex-FINAL não é apagada"
    assert any("nova-hero" in item["arquivo"] for item in report["auditoria"])
    _, inventario = editorial.curated_inventory(pasta, nome)
    hero = next(slot for slot in inventario if slot["slot_name"] == "IMG-HERO")
    assert hero["preenchido"]


def test_publicacao_nao_duplica_imagens_ja_publicadas(monkeypatch, tmp_path: Path):
    import pipeline_imagens

    final = tmp_path / "AFGHAN_FINAL"
    final.mkdir()
    slot = editorial.build_slots("Afghan")[1]
    _png(final / "029AFGHAN 2 IMG-HERO 1.png")

    uploads: list[str] = []

    class Response:
        status_code = 200
        text = ""
        def __init__(self, data): self.data = data
        def json(self): return self.data

    class Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get(self, *args, **kwargs):
            blocos = []
            if uploads:
                blocos.append({
                    "id": "imagem-1",
                    "type": "image",
                    "image": {"caption": [{"type": "text", "text": {"content": f"[{slot['slot_name']}] {slot['nome_seo']}"}}]},
                })
            return Response({"results": blocos, "has_more": False})
        async def post(self, url, **kwargs):
            if url.endswith("file_uploads"):
                upload_id = f"upload-{len(uploads) + 1}"
                uploads.append(upload_id)
                return Response({"id": upload_id})
            return Response({"status": "uploaded"})
        async def patch(self, url, **kwargs):
            return Response({"results": [{"id": f"bloco-{len(uploads)}"}]})

    monkeypatch.setenv("NOTION_TOKEN", "test")
    monkeypatch.setattr("httpx.AsyncClient", lambda **kwargs: Client())
    primeira = asyncio.run(pipeline_imagens._publicar_slots_no_notion(final, "Afghan", [slot], "pagina-teste"))
    assert [item["status"] for item in primeira["resultados"]] == ["publicado"]
    segunda = asyncio.run(pipeline_imagens._publicar_slots_no_notion(final, "Afghan", [slot], "pagina-teste"))
    assert [item["status"] for item in segunda["resultados"]] == ["ja_publicado"]
    assert len(uploads) == 1, "a republicação não deve subir a mesma imagem de novo"


def _raiz_real() -> Path:
    return Path(r"D:\IDsetters\LIVRO 1 - MODA EXTRAORDINÁRIA\1001 ESTÉTICAS")


def test_saneamento_preview_no_acervo_real_e_somente_leitura():
    """Valida a triagem contra o acervo REAL (pula se a pasta não existir).

    A prévia nunca move nada: todos os arquivos apontados como deslocados
    precisam continuar exatamente onde estavam após o plano. `incluir_final`
    fica desligado aqui para não varrer centenas de milhares de arquivos nas
    pastas FINAL a cada rodada da suíte — o botão da UI cobre esse caso.
    """
    raiz = _raiz_real()
    if not raiz.is_dir():
        return
    plano = asyncio.run(saneamento.plano_saneamento(raiz, incluir_final=False, limite_esteticas=40))
    assert plano["esteticas"], "o acervo real precisa produzir um plano"
    assert plano["total_movimentos"] == sum(len(e["deslocados"]) for e in plano["esteticas"])
    for entrada in plano["esteticas"]:
        for item in entrada["deslocados"]:
            assert Path(item["arquivo"]).is_file(), "a prévia não pode mover nada"
            assert item["confianca"] >= 0.75
            assert item["motivo"]


def test_conversao_webp_real_por_endpoint_quando_acervo_presente():
    """Conversão WebP/SEO REAL via endpoint (pula se o acervo não existir).

    Cria apenas cópias otimizadas em `_webp_notion` dentro do FINAL — os
    originais permanecem intocados.
    """
    raiz = _raiz_real()
    final = raiz / "Afghan Aesthetic" / "AFGHAN_FINAL"
    if not final.is_dir():
        return
    from fastapi.testclient import TestClient

    import pipeline_imagens

    with TestClient(pipeline_imagens.app) as client:
        inventario = client.get("/pasta/Afghan/slots", params={"pasta_raiz": str(raiz)})
        assert inventario.status_code == 200
        dados = inventario.json()
        assert dados["estetica"] == "Afghan"
        assert dados["slots"], "o inventário real precisa listar os slots"
        resposta = client.post("/pasta/Afghan/converter-webp", json={"pasta_raiz": str(raiz)})
        assert resposta.status_code == 200
        resultados = resposta.json().get("resultados") or []
        assert resultados, "a conversão precisa reportar os slots"
        webps = list((final / "_webp_notion").glob("*.webp"))
        assert webps, "a conversão precisa produzir arquivos WebP com nome SEO"
        assert all("afghan" in p.name.lower() or "IMG-" in p.name for p in webps[:5])