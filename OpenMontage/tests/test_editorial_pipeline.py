from __future__ import annotations
import asyncio
from pathlib import Path
from types import SimpleNamespace
from PIL import Image
import py_compile
import pytest
import aesthetics_pipeline as editorial
import curadoria_editorial


def test_application_modules_compile():
    for module in ("pipeline_imagens.py", "aesthetics_pipeline.py", "curadoria_editorial.py", "gemini_image_generator.py", "gerar_lote_gemini.py", "editorial_prompts.py", "tools/graphics/google_imagen.py"):
        py_compile.compile(str(Path(__file__).parents[1] / module), doraise=True)

import gemini_image_generator
import curation_providers


def test_alt_text_truncation_cuts_at_sentence_or_word_boundary():
    # A bare texto[:limite] cut mid-word/mid-sentence — exactly the "legenda
    # sempre corta o texto pela metade" bug report. Must prefer the last
    # sentence end, then the last word boundary, never an arbitrary byte cut.
    longo = "A short sentence that ends cleanly. Another one follows after it goes on a bit more for padding purposes here."
    assert curation_providers._truncar_na_fronteira(longo, 50) == "A short sentence that ends cleanly."
    curto = "short text"
    assert curation_providers._truncar_na_fronteira(curto, 50) == curto


def test_official_taxonomy_has_1001_entries_and_genesis_contract():
    taxonomy = editorial.load_taxonomy()
    assert len(taxonomy) == 1001
    slots = editorial.build_slots("GENESIS")
    assert slots[0]["nome_arquivo"] == "GENESIS 0 IMG-INTRO"
    assert slots[4]["nome_arquivo"] == "GENESIS 4 IMG-ARCHETYPE Primordial Originator"
    assert slots[8]["nome_arquivo"] == "GENESIS 8 IMG-SUBSTYLE MINIMALIST GENESIS"
    assert slots[-4]["nome_arquivo"] == "GENESIS 13 IMG-FINAL"
    assert slots[-1]["nome_arquivo"] == "GENESIS 6.3 IMG-INTERIOR SPACES"
    assert "Primordial Originator" in slots[4]["prompt"]
    assert "past on the left and future on the right" in slots[-4]["prompt"]
    assert slots[5]["nome_seo"].endswith("tactile sensory fashion editorial material atmosphere")


def test_range_is_inclusive_and_case_punctuation_insensitive():
    selected = editorial.resolve_range("aeropunk", "bio-tech")
    assert len(selected) == 74
    assert selected[0]["nome"] == "Aeropunk"
    assert selected[-1]["nome"] == "BioTech"


def test_range_accepts_taxonomy_numbers_crossing_the_1000_boundary():
    # "numero" is zero-padded text ("043", "1001") in the taxonomy file;
    # sorting/positioning it as a plain string instead of int() put "1000"
    # and "1001" right after "099" instead of at the very end — any range
    # ending past 999 (like 43 -> 1001) silently resolved to a tiny,
    # unrelated slice instead of the real ~959-entry range.
    selected = editorial.resolve_range("43", "1001")
    assert len(selected) == 959
    assert selected[0]["numero"] == "043"
    assert selected[-1]["numero"] == "1001"


def test_resolve_real_folder_numbered_name(tmp_path: Path):
    folder = tmp_path / "1GENESIS"
    folder.mkdir()
    assert editorial.resolve_aesthetic_folder(tmp_path, "GENESIS") == folder
    assert editorial.final_folder(folder, "GENESIS").name == "GENESIS FINAL"


def test_curator_copies_legacy_choice_without_touching_original(tmp_path: Path):
    folder = tmp_path / "Aeropunk"
    legacy_folder = folder / "AEROPUNK_FINAL"
    legacy_folder.mkdir(parents=True)
    original = legacy_folder / "026-aeropunk-hero.webp"
    Image.new("RGB", (20, 20), "blue").save(original)
    async def no_vision(*args):
        raise AssertionError("explicit legacy image should not need vision")
    result = asyncio.run(curadoria_editorial.curate_aesthetic(str(tmp_path), "Aeropunk", "quality", 0, False, no_vision))
    assert original.is_file()
    selected = editorial.find_slot_files(legacy_folder, editorial.build_slots("Aeropunk")[1])
    assert any("iconic avant garde fashion editorial" in file.name for file in selected)
    assert result["slots_preenchidos"] == 1


def test_generation_skips_existing_and_only_calls_missing(monkeypatch, tmp_path: Path):
    slots = editorial.build_slots("GENESIS")[:2]
    existing = tmp_path / f"{slots[0]['nome_seo']}.png"
    existing.write_bytes(b"original")
    called = []
    def fake_generate(prompt, output, model, references, aspect_ratio="4:5"):
        called.append(output.name)
        output.write_bytes(b"generated")
        return output
    monkeypatch.setattr(gemini_image_generator, "generate_image", fake_generate)
    result = asyncio.run(gemini_image_generator.generate_missing_slots(slots, tmp_path))
    assert called == [f"{slots[1]['nome_seo']}.png"]
    assert existing.read_bytes() == b"original"
    assert result["existentes"] == ["IMG-INTRO"]


def test_generation_skips_slot_already_filled_under_a_different_filename(monkeypatch, tmp_path: Path):
    # mover_slot (drag-and-drop move/swap between slots) renames the file to
    # the destination slot's canonical name, adding a " - 2" suffix when that
    # slot already had an occupant — same variant-suffix convention used
    # everywhere else in the pipeline (find_slot_files/slot_pattern). The
    # slot is genuinely filled and curated_inventory's "preenchido" flag
    # (which run_gerar_faltantes_job/run_range_gerar_imagens_job use to build
    # their "missing" list) correctly recognizes that. But generate_missing_slots
    # has its OWN, weaker existence check (exact "{nome_seo}.*" glob only) —
    # so if that pre-filtered "missing" list goes stale (e.g. the user moves
    # an image into the slot while a big range job is already queued/running)
    # this second check must not fire a redundant generation into a filled slot.
    slots = editorial.build_slots("GENESIS")[:2]
    variant = tmp_path / f"{slots[0]['nome_seo']} - 2.png"
    variant.write_bytes(b"moved-into-this-slot")
    called = []
    def fake_generate(prompt, output, model, references, aspect_ratio="4:5"):
        called.append(output.name)
        output.write_bytes(b"generated")
        return output
    monkeypatch.setattr(gemini_image_generator, "generate_image", fake_generate)
    result = asyncio.run(gemini_image_generator.generate_missing_slots(slots, tmp_path))
    assert called == [f"{slots[1]['nome_seo']}.png"]
    assert variant.read_bytes() == b"moved-into-this-slot"
    assert result["existentes"] == ["IMG-INTRO"]


def test_gemini_uses_generate_content_not_predict(monkeypatch, tmp_path: Path):
    import tools.google_credentials as credentials
    captured = {}
    class Models:
        def generate_content(self, **kwargs):
            captured.update(kwargs)
            part = SimpleNamespace(inline_data=SimpleNamespace(data=b"image"))
            return SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))])
    monkeypatch.setattr(credentials, "get_genai_client", lambda: SimpleNamespace(models=Models()))
    output = tmp_path / "image.png"
    gemini_image_generator.generate_image("portrait", output)
    assert output.read_bytes() == b"image"
    assert captured["model"] == "gemini-3.1-flash-image"
    assert captured["config"].image_config.aspect_ratio == "4:5"


def test_gemini_accepts_16_9_aspect_ratio(monkeypatch, tmp_path: Path):
    import tools.google_credentials as credentials
    captured = {}
    class Models:
        def generate_content(self, **kwargs):
            captured.update(kwargs)
            part = SimpleNamespace(inline_data=SimpleNamespace(data=b"image"))
            return SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))])
    monkeypatch.setattr(credentials, "get_genai_client", lambda: SimpleNamespace(models=Models()))
    output = tmp_path / "image.png"
    gemini_image_generator.generate_image("landscape", output, aspect_ratio="16:9")
    assert captured["config"].image_config.aspect_ratio == "16:9"


def test_gemini_rejects_unsupported_aspect_ratio(tmp_path: Path):
    with pytest.raises(ValueError):
        gemini_image_generator.generate_image("x", tmp_path / "image.png", aspect_ratio="1:1")


def test_retired_imagen_is_rejected_without_network():
    from tools.graphics.google_imagen import GoogleImagen
    result = GoogleImagen().execute({"model": "imagen-4.0-generate-001", "prompt": "test"})
    assert not result.success
    assert "descontinuado" in result.error



def test_multiword_aesthetic_names_map_to_their_slots(tmp_path: Path):
    slot = editorial.build_slots("Abstract Art")[1]
    for name in (
        "011ABSTRACT ART 20 IMG-HERO 1.png",
        "ABSTRACT ART 1 IMG-HERO iconic editorial - 2.webp",
    ):
        Image.new("RGB", (8, 8), "blue").save(tmp_path / name)
    assert [path.name for path in editorial.find_slot_files(tmp_path, slot)] == [
        "ABSTRACT ART 1 IMG-HERO iconic editorial - 2.webp",
        "011ABSTRACT ART 20 IMG-HERO 1.png",
    ]


def test_afghan_aesthetic_folder_resolves_from_root_and_direct_final(tmp_path: Path):
    aesthetic = tmp_path / "Afghan Aesthetic"
    final = aesthetic / "AFGHAN_FINAL"
    final.mkdir(parents=True)
    assert editorial.resolve_aesthetic_folder(tmp_path, "Afghan") == aesthetic
    assert editorial.resolve_aesthetic_folder(aesthetic, "Afghan") == aesthetic
    assert editorial.resolve_aesthetic_folder(final, "Afghan") == final
    assert editorial.final_folder(aesthetic, "Afghan") == final
    assert editorial.final_folder(final, "Afghan") == final


def test_legacy_sequential_names_map_to_slots_with_up_to_three_variants(tmp_path: Path):
    folder = tmp_path / "Afghan Aesthetic"
    final = folder / "AFGHAN_FINAL"
    final.mkdir(parents=True)
    names = [
        "029AFGHAN 0 IMG-INTRO.webp",
        "029AFGHAN 1 IMG-HERO INTRO.png",
        "029AFGHAN 2 IMG-HERO 1.png",
        "029AFGHAN 3 IMG-HERO 2.png",
        "029AFGHAN 4 IMG-FORM 1.png",
        "029AFGHAN 5 IMG-FORM.png",
        "029AFGHAN 6 IMG-ANATOMY 1.webp",
        "029AFGHAN 9 IMG-ARCHETYPE Crossroads Keeper.png",
        "029AFGHAN 11 IMG-FUNCTION.png",
        "029AFGHAN 12 IMG-FUNCTION (2).png",
        "029AFGHAN 18 IMG-SUBSTYLE BACTRIAN SILK ROAD LEGACY.png",
        "029AFGHAN 19 IMG-SUBSTYLE NOMADIC AFGHAN.png",
        "029AFGHAN 20 IMG-SUBSTYLE NOMADIC AFGHAN (2).webp",
        "029AFGHAN 22 IMG-SUBSTYLE TEXTILE AFGHAN 1.png",
        "029AFGHAN 23 IMG-SUBSTYLE TEXTILE AFGHAN.png",
        "029AFGHAN 14 IMG-FASHION.webp",
        "029AFGHAN 15 IMG-FASHION (2).jpg",
        "029AFGHAN 16 IMG-BEAUTY.png",
        "029AFGHAN 17 IMG-INTERIOR SPACES.png",
        "029AFGHAN 28 IMG-FINAL.png",
        "029AFGHAN 29 IMG-FINAL (2).png",
    ]
    for i, name in enumerate(names):
        # Distinct pixel content per file: curated_inventory now dedupes
        # byte-identical copies within a slot (never counting the same
        # picture twice), so fixtures standing in for different photos must
        # actually differ.
        Image.new("RGB", (8, 8), (i % 256, (i * 7) % 256, (i * 13) % 256)).save(final / name)
    destination, inventory = editorial.curated_inventory(folder, "Afghan")
    assert destination == final
    by_slot = {slot["slot_name"]: slot for slot in inventory}
    hero = by_slot["IMG-HERO"]
    assert hero["preenchido"] and not hero["conflitos"]
    assert hero["arquivos"] == [
        "029AFGHAN 1 IMG-HERO INTRO.png",
        "029AFGHAN 2 IMG-HERO 1.png",
        "029AFGHAN 3 IMG-HERO 2.png",
    ]
    assert len(by_slot["IMG-FORM"]["arquivos"]) == 2
    assert by_slot["IMG-FUNCTION"]["arquivos"] == [
        "029AFGHAN 11 IMG-FUNCTION.png",
        "029AFGHAN 12 IMG-FUNCTION (2).png",
    ]
    # Substyles must never bleed into each other.
    assert by_slot["IMG-SUBSTYLE TEXTILE AFGHAN"]["arquivos"] == [
        "029AFGHAN 22 IMG-SUBSTYLE TEXTILE AFGHAN 1.png",
        "029AFGHAN 23 IMG-SUBSTYLE TEXTILE AFGHAN.png",
    ]
    assert len(by_slot["IMG-SUBSTYLE NOMADIC AFGHAN"]["arquivos"]) == 2
    assert len(by_slot["IMG-SUBSTYLE BACTRIAN SILK ROAD LEGACY"]["arquivos"]) == 1
    # Extra editorial slots are discovered, not ignored.
    assert by_slot["IMG-FASHION"]["arquivos"] == [
        "029AFGHAN 14 IMG-FASHION.webp",
        "029AFGHAN 15 IMG-FASHION (2).jpg",
    ]
    assert len(by_slot["IMG-BEAUTY"]["arquivos"]) == 1
    assert len(by_slot["IMG-INTERIOR SPACES"]["arquivos"]) == 1
    assert len(by_slot["IMG-FINAL"]["arquivos"]) == 2
    # Nothing was double-claimed by two slots.
    claimed = [arquivo for slot in inventory for arquivo in slot["arquivos"]]
    assert len(claimed) == len(set(claimed)) == len(names)


def test_more_than_three_images_in_one_slot_is_a_conflict(tmp_path: Path):
    folder = tmp_path / "Afghan Aesthetic"
    final = folder / "AFGHAN_FINAL"
    final.mkdir(parents=True)
    for index in range(4):
        # Distinct content per file — curated_inventory dedupes byte-identical
        # copies, and this test needs 4 genuinely different images to trigger
        # the "more than MAX_IMAGES_PER_SLOT" conflict.
        Image.new("RGB", (8, 8), (index * 40, 0, 0)).save(final / f"029AFGHAN {index} IMG-HERO {index}.png")
    _, inventory = editorial.curated_inventory(folder, "Afghan")
    hero = next(slot for slot in inventory if slot["slot_name"] == "IMG-HERO")
    assert not hero["preenchido"]
    assert len(hero["conflitos"]) == 4


def test_real_afghan_folder_inventory_when_present():
    root = Path(r"D:\IDsetters\LIVRO 1 - MODA EXTRAORDINÁRIA\1001 ESTÉTICAS")
    if not (root / "Afghan Aesthetic" / "AFGHAN_FINAL").is_dir():
        return
    folder = editorial.resolve_aesthetic_folder(root, "Afghan")
    _, inventory = editorial.curated_inventory(folder, "Afghan")
    assert all(slot["preenchido"] for slot in inventory)
    assert not any(slot["conflitos"] for slot in inventory)
    assert sum(len(slot["arquivos"]) for slot in inventory) == 30
def test_webp_conversion_renames_to_seo_filename(tmp_path: Path):
    import pipeline_imagens
    source = tmp_path / "029AFGHAN 2 IMG-HERO 1.png"
    Image.new("RGB", (100, 100), "red").save(source)
    slot = editorial.build_slots("Afghan")[1]  # IMG-HERO
    result = pipeline_imagens._converter_para_webp(source, tmp_path / "webp", nome_seo=slot["nome_seo"], variante=1, total_variantes=3)
    assert result.name == "AFGHAN 1 IMG-HERO iconic avant garde fashion editorial - 1.webp"
    assert result.exists()
    with Image.open(result) as img:
        assert img.format == "WEBP"


def test_webp_conversion_single_variant_no_suffix(tmp_path: Path):
    import pipeline_imagens
    source = tmp_path / "029AFGHAN 0 IMG-INTRO.png"
    Image.new("RGB", (100, 100), "blue").save(source)
    slot = editorial.build_slots("Afghan")[0]  # IMG-INTRO
    result = pipeline_imagens._converter_para_webp(source, tmp_path / "webp", nome_seo=slot["nome_seo"], variante=1, total_variantes=1)
    assert result.name == "AFGHAN 0 IMG-INTRO aesthetic title fashion art poster.webp"
    assert result.exists()



    assert editorial.taxonomy_entry("Afghan")["notion_url"] == "https://app.notion.com/p/2767f812e1628060af6af0afa10487b8"



def test_webp_conversion_is_real(tmp_path: Path):
    import pipeline_imagens
    source = tmp_path / "source.png"
    Image.new("RGB", (3000, 1000), "blue").save(source)
    result = pipeline_imagens._converter_para_webp(source, tmp_path / "webp")
    with Image.open(result) as converted:
        assert converted.format == "WEBP"
        assert converted.size == (2400, 800)


def test_notion_upload_uses_single_part_and_webp(monkeypatch, tmp_path: Path):
    import pipeline_imagens
    folder = tmp_path / "FINAL"
    folder.mkdir()
    slot = editorial.build_slots("GENESIS")[5]
    Image.new("RGB", (20, 20), "green").save(folder / f"{slot['nome_seo']}.png")
    calls = []
    class Response:
        status_code = 200
        text = ""
        def __init__(self, data): self.data = data
        def json(self): return self.data
    class Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get(self, *args, **kwargs):
            return Response({"results": [{"id": "anchor", "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "Embodied Resonance"}]}}], "has_more": False})
        async def post(self, url, **kwargs):
            calls.append((url, kwargs))
            if url.endswith("file_uploads"):
                return Response({"id": "upload-id", "upload_url": "https://upload.test"})
            return Response({"status": "uploaded"})
        async def patch(self, url, **kwargs):
            calls.append((url, kwargs))
            return Response({"results": [{"id": "image-id", "type": "image"}]})
    monkeypatch.setenv("NOTION_TOKEN", "test")
    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: Client())
    result = asyncio.run(pipeline_imagens._publicar_slots_no_notion(folder, "GENESIS", [slot], "2777f812-e162-808b-9244-f79a66c2f1c5"))
    assert result["resultados"][0]["status"] == "publicado"
    create = next(kwargs for url, kwargs in calls if url.endswith("file_uploads"))
    assert create["json"]["mode"] == "single_part"
    assert create["json"]["content_type"] == "image/webp"


def test_img_intro_is_set_as_page_cover_not_a_body_block(monkeypatch, tmp_path: Path):
    import pipeline_imagens
    folder = tmp_path / "FINAL"
    folder.mkdir()
    slot = editorial.build_slots("Afghan")[0]  # IMG-INTRO
    Image.new("RGB", (100, 100), "blue").save(folder / "029AFGHAN 0 IMG-INTRO.png")
    calls = []

    class Response:
        status_code = 200
        text = ""
        def __init__(self, data): self.data = data
        def json(self): return self.data

    class Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get(self, url, **kwargs):
            if url.endswith(f"/pages/2767f812e1628060af6af0afa10487b8"):
                return Response({"cover": None})
            return Response({"results": [], "has_more": False})
        async def post(self, url, **kwargs):
            if url.endswith("file_uploads"):
                return Response({"id": "cover-upload-id", "upload_url": "https://upload.test"})
            return Response({"status": "uploaded"})
        async def patch(self, url, **kwargs):
            calls.append((url, kwargs.get("json", {})))
            return Response({"cover": {"type": "file_upload"}})

    monkeypatch.setenv("NOTION_TOKEN", "test")
    monkeypatch.setattr("httpx.AsyncClient", lambda **kwargs: Client())
    result = asyncio.run(pipeline_imagens._publicar_slots_no_notion(folder, "Afghan", [slot], "2767f812e1628060af6af0afa10487b8"))
    assert result["resultados"][0]["status"] == "capa_definida"
    capa_calls = [corpo for url, corpo in calls if url.endswith("/pages/2767f812e1628060af6af0afa10487b8")]
    assert capa_calls == [{"cover": {"type": "file_upload", "file_upload": {"id": "cover-upload-id"}}}]
    # No image block was ever inserted for IMG-INTRO.
    assert not any(url.endswith("/children") for url, _ in calls)


def test_range_preview_is_read_only_and_respects_bounds(tmp_path: Path):
    from fastapi.testclient import TestClient
    import pipeline_imagens
    (tmp_path / "Aeropunk").mkdir()
    (tmp_path / "BioTech").mkdir()
    with TestClient(pipeline_imagens.app) as client:
        response = client.post("/range/preview", json={"pasta_raiz": str(tmp_path), "start_nome": "Aeropunk", "end_nome": "BioTech"})
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 74
    assert not (tmp_path / "Aeropunk" / "AEROPUNK FINAL").exists()
    assert data["esteticas"][0]["nome"] == "Aeropunk"
    assert data["esteticas"][-1]["nome"] == "BioTech"



def test_range_generation_uses_only_selected_aesthetic(monkeypatch, tmp_path: Path):
    import pipeline_imagens
    (tmp_path / "Aeropunk").mkdir()
    called = []
    async def fake_generate(slots, destination, model, references, aspect_ratio="4:5"):
        called.append((len(slots), destination.name, model, references))
        return {"geradas": [], "falhas": [], "existentes": []}
    monkeypatch.setattr("gemini_image_generator.generate_missing_slots", fake_generate)
    req = pipeline_imagens.RangeOperationRequest(start_nome="Aeropunk", end_nome="Aeropunk", operacao="gerar_imagens", pasta_raiz=str(tmp_path))
    job = pipeline_imagens.create_job("test", 1)
    asyncio.run(pipeline_imagens.run_range_gerar_imagens_job(job, req, ["Aeropunk"]))
    assert len(called) == 1
    assert called[0][0] == 19
    assert called[0][1] == "AEROPUNK FINAL"


def test_range_route_dispatches_only_selected_aesthetic(monkeypatch, tmp_path: Path):
    from fastapi.testclient import TestClient
    import pipeline_imagens
    (tmp_path / "Aeropunk").mkdir()
    called = []
    async def fake_generate(slots, destination, model, references, aspect_ratio="4:5"):
        called.append(destination.name)
        return {"geradas": [], "falhas": [], "existentes": []}
    monkeypatch.setattr("gemini_image_generator.generate_missing_slots", fake_generate)
    with TestClient(pipeline_imagens.app) as client:
        response = client.post("/range/operacao", json={"start_nome": "Aeropunk", "end_nome": "Aeropunk", "operacao": "gerar_imagens", "pasta_raiz": str(tmp_path)})
        assert response.status_code == 200, response.text
        job_id = response.json()["job_id"]
        job = client.get(f"/progresso/{job_id}").json()
    assert called == ["AEROPUNK FINAL"]
    assert job["status"] == "concluido"


def test_range_operacao_accepts_taxonomy_numbers_across_1000_boundary(tmp_path: Path):
    from fastapi.testclient import TestClient
    import pipeline_imagens
    with TestClient(pipeline_imagens.app) as client:
        response = client.post("/range/operacao", json={
            "start_nome": "43", "end_nome": "1001", "operacao": "gerar_imagens",
            "pasta_raiz": str(tmp_path), "dry_run": True,
        })
        assert response.status_code == 200, response.text
        data = response.json()
    assert data["total"] == 959
    assert data["esteticas"][0] == "AMAZONIAN LOWLAND"
    assert data["esteticas"][-1] == "ZOOT SUIT"


def test_direct_final_path_is_used_by_slots_endpoint(tmp_path: Path):
    from fastapi.testclient import TestClient
    import pipeline_imagens

    final = tmp_path / "Afghan Aesthetic" / "AFGHAN_FINAL"
    final.mkdir(parents=True)
    slot = editorial.build_slots("Afghan")[1]
    Image.new("RGB", (20, 20), "blue").save(final / "029AFGHAN 2 IMG-HERO 1.png")
    with TestClient(pipeline_imagens.app) as client:
        response = client.get("/pasta/Afghan/slots", params={"pasta_raiz": str(final)})
    assert response.status_code == 200
    data = response.json()
    assert Path(data["pasta"]) == final
    hero = next(item for item in data["slots"] if item["slot_name"] == "IMG-HERO")
    assert hero["arquivos"] == ["029AFGHAN 2 IMG-HERO 1.png"]


def test_notion_publishes_three_variants_in_order_on_same_page(monkeypatch, tmp_path: Path):
    import pipeline_imagens

    final = tmp_path / "AFGHAN_FINAL"
    final.mkdir()
    slot = editorial.build_slots("Afghan")[1]
    for index in range(3):
        # Distinct content per variant — identical bytes would now dedupe to one file.
        Image.new("RGB", (20, 20), (0, index * 60, 255)).save(final / f"029AFGHAN {index + 1} IMG-HERO {index}.png")

    class Response:
        status_code = 200
        text = ""
        def __init__(self, data): self.data = data
        def json(self): return self.data

    patches = []
    uploads = []

    class Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get(self, *args, **kwargs):
            return Response({"results": [
                {"id": "before-form", "type": "paragraph", "paragraph": {"rich_text": []}},
                {"id": "form", "type": "heading_2", "heading_2": {"rich_text": [{"plain_text": "FORM — VISUAL & STRUCTURAL DNA"}]}},
            ], "has_more": False})
        async def post(self, url, **kwargs):
            if url.endswith("file_uploads"):
                upload_id = f"upload-{len(uploads) + 1}"
                uploads.append(upload_id)
                return Response({"id": upload_id, "upload_url": "https://upload.test"})
            return Response({"status": "uploaded"})
        async def patch(self, url, **kwargs):
            # "after" must travel in the JSON body — the Notion API rejects it
            # as a query string parameter ("query failed validation: query.after
            # should be not present"). kwargs must never carry "params" here.
            assert "params" not in kwargs
            patches.append((url, kwargs.get("json", {})))
            image_id = f"image-{len(patches)}"
            return Response({"results": [{"id": image_id, "type": "image", "image": {"caption": []}}]})

    monkeypatch.setenv("NOTION_TOKEN", "test")
    monkeypatch.setattr("httpx.AsyncClient", lambda **kwargs: Client())
    result = asyncio.run(pipeline_imagens._publicar_slots_no_notion(final, "Afghan", [slot], "2767f812-e162-8060-af6a-f0afa10487b8"))
    assert [item["status"] for item in result["resultados"]] == ["publicado"] * 3
    assert len(patches) == len(uploads) == 3
    assert all(url.endswith("/blocks/2767f812-e162-8060-af6a-f0afa10487b8/children") for url, _ in patches)
    assert [corpo.get("after") for _, corpo in patches] == ["before-form", "image-1", "image-2"]
    converted = sorted((final / "_webp_notion").glob("*.webp"))
    assert len(converted) == 3
    assert all("AFGHAN 1 IMG-HERO iconic avant garde fashion editorial - " in path.name for path in converted)


def test_gemini_key_takes_precedence_over_legacy_google_key(monkeypatch):
    import tools.google_credentials as credentials

    captured = {}
    def fake_client(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace()
    monkeypatch.setattr("google.genai.Client", fake_client)
    monkeypatch.setenv("GEMINI_API_KEY", "working-gemini-key")
    monkeypatch.setenv("GOOGLE_API_KEY", "legacy-denied-key")
    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)
    monkeypatch.delenv("GOOGLE_GENAI_USE_ENTERPRISE", raising=False)
    credentials.get_genai_client()
    assert captured["api_key"] == "working-gemini-key"


