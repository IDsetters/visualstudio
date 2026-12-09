"""Orchestration for safe range curation and missing-slot generation."""
from __future__ import annotations
import pathlib
import shutil
from typing import Any, Awaitable, Callable
import aesthetics_pipeline as editorial

VisionAudit = Callable[[pathlib.Path, list[dict[str, Any]], str], Awaitable[dict[str, Any]]]

PASTA_EX_FINAL = "_ex-FINAL (nao escolhidas)"


def _arquivar_em_ex_final(destination: pathlib.Path, arquivo: pathlib.Path) -> pathlib.Path:
    """Arquiva a escolha anterior em '_ex-FINAL (nao escolhidas)' sem apagar.

    `destination` é a pasta <ESTETICA> FINAL; o arquivo sai dela e vai para a
    pasta-irmã de descartes, com sufixo (2), (3)… em caso de colisão de nome.
    """
    ex_final = destination.parent / PASTA_EX_FINAL
    ex_final.mkdir(parents=True, exist_ok=True)
    alvo = ex_final / arquivo.name
    sufixo = 2
    while alvo.exists():
        alvo = ex_final / f"{arquivo.stem} ({sufixo}){arquivo.suffix.lower()}"
        sufixo += 1
    shutil.move(str(arquivo), str(alvo))
    return alvo


def _sharpness(path: pathlib.Path) -> float:
    try:
        import numpy as np
        from PIL import Image
        with Image.open(path) as source:
            image = source.convert("L")
            image.thumbnail((512, 512))
            array = np.asarray(image, dtype="float64")
        laplacian = -4 * array + np.roll(array, 1, 0) + np.roll(array, -1, 0) + np.roll(array, 1, 1) + np.roll(array, -1, 1)
        return float(laplacian[1:-1, 1:-1].var())
    except Exception:
        return 0.0


async def curate_aesthetic(root: str, name: str, criterion: str, limit: int, use_vision: bool, vision_audit: VisionAudit, dry_run: bool = False, generate: bool = False, model: str | None = None) -> dict[str, Any]:
    from gemini_image_generator import IMAGE_MODELS, DEFAULT_MODEL
    model = model or DEFAULT_MODEL
    if model not in IMAGE_MODELS:
        raise ValueError(f"Modelo Gemini inválido: {model}")
    folder = editorial.resolve_aesthetic_folder(root, name)
    destination, slots = editorial.curated_inventory(folder, name, create=not dry_run)

    # Normalize legacy names to the canonical SEO filename BEFORE computing
    # what's missing. find_slot_files already recognizes legacy kebab/sequential
    # names, so a slot can be "preenchido" while still carrying a raw name like
    # "026-aeropunk-hero.webp". Copy ALL variants to the SEO name with variant
    # suffixes so the FINAL folder and the Notion upload both use the optimized
    # descriptor. Remove legacy originals after copying to avoid re-processing.
    audit = []
    if not dry_run:
        for slot in slots:
            files = editorial.find_slot_files(destination, slot)
            if not files:
                continue
            total_variantes = len(files)
            for variante, arquivo in enumerate(files, start=1):
                seo_target = f"{slot['nome_seo']}{' - ' + str(variante) if total_variantes > 1 else ''}{arquivo.suffix.lower()}"
                if arquivo.name != seo_target:
                    # Regra do projeto (CURADORIA_1001.md): originais nunca são
                    # movidos nem apagados pela curadoria. A cópia só acontece
                    # quando o alvo SEO ainda não existe, então reexecutar não
                    # acumula variantes duplicadas.
                    if not (destination / seo_target).exists():
                        editorial.copy_selected_image(arquivo, destination, slot, variante=variante, total_variantes=total_variantes)
                        audit.append({"arquivo": str(arquivo), "aprovado": True, "origem": "normalizado_seo", "slot_index": slot["index"], "variante": variante})
        destination, slots = editorial.curated_inventory(folder, name)

    missing = {slot["index"] for slot in slots if not slot["preenchido"] and not slot["conflitos"]}
    # Legacy selections may have explicit editorial filenames in the source FINAL.
    for slot in slots:
        if slot["index"] not in missing:
            continue
        named = editorial.find_slot_files(destination, {**slot, "nome_arquivo": slot["nome_arquivo"].replace(" IMG-ARCHETYPE " + (slot["archetype"] or ""), " IMG-ARCHETYPE")})
        if named:
            audit.append({"arquivo": str(named[0]), "aprovado": True, "origem": "slot_legado", "slot_index": slot["index"]})
            if not dry_run and named[0].name != f"{slot['nome_seo']}{named[0].suffix.lower()}":
                # Keep the documented behaviour: legacy picks are copied to the
                # canonical SEO filename (original preserved). find_slot_files
                # already recognizes the legacy name, so this only runs when
                # the slot was still empty in the modern naming.
                editorial.copy_selected_image(named[0], destination, slot)
            missing.discard(slot["index"])
    for slot in slots:
        if slot["index"] not in missing:
            continue
        legacy = editorial.find_legacy_selection(folder, name, slot)
        if len(legacy) == 1:
            audit.append({"arquivo": str(legacy[0]), "aprovado": True, "origem": "nome_legado", "slot_index": slot["index"]})
            if not dry_run:
                editorial.copy_selected_image(legacy[0], destination, slot)
            missing.discard(slot["index"])
    if use_vision and missing:
        candidates = sorted(editorial.candidate_images(folder, name), key=_sharpness, reverse=True)[:limit]
        for candidate in candidates:
            if not missing:
                break
            available = [slot for slot in slots if slot["index"] in missing]
            result = await vision_audit(candidate, available, criterion)
            audit.append({"arquivo": str(candidate), **result})
            slot_index = result.get("slot_index")
            if result.get("aprovado") and float(result.get("confianca") or 0) >= 0.8 and isinstance(slot_index, int) and slot_index in missing:
                slot = next(slot for slot in slots if slot["index"] == slot_index)
                if not dry_run:
                    editorial.copy_selected_image(candidate, destination, slot)
                missing.discard(slot_index)
    _, final_slots = editorial.curated_inventory(folder, name)
    missing_slots = [slot for slot in final_slots if not slot["preenchido"] and not slot["conflitos"]]
    generation = None
    if generate and missing_slots and not dry_run:
        from gemini_image_generator import generate_missing_slots
        generation = await generate_missing_slots(missing_slots, destination, model)
        _, final_slots = editorial.curated_inventory(folder, name)
        missing_slots = [slot for slot in final_slots if not slot["preenchido"] and not slot["conflitos"]]
    report = {"estetica": editorial.taxonomy_entry(name)["nome"], "pasta_final": str(destination), "dry_run": dry_run, "slots_total": len(final_slots), "slots_preenchidos": len(final_slots) - len(missing_slots), "completa": not missing_slots and not any(len(slot["conflitos"]) > 1 for slot in final_slots), "slots_faltantes": [{"index": slot["index"], "slot": slot["slot_name"], "prompt": slot["prompt"]} for slot in missing_slots], "conflitos": [{"slot": slot["slot_name"], "arquivos": slot["conflitos"]} for slot in final_slots if len(slot["conflitos"]) > 1], "auditoria": audit, "geracao": generation}
    if not dry_run:
        editorial.write_manifest(destination, name, report)
    return report


async def curadoria_inteligente(
    root: str,
    name: str,
    criterion: str,
    limit: int,
    audit: VisionAudit,
    dry_run: bool = False,
    incluir_ex_final: bool = True,
    modo: str = "preencher",
) -> dict[str, Any]:
    """Passo 2 do workflow: reúne raiz + _ex-FINAL + _FINAL e escolhe por slot.

    Diferenças para curate_aesthetic:
    - o pool inclui explicitamente '_ex-FINAL (nao escolhidas)' (frequentemente
      com imagens melhores do que as escolhidas originalmente);
    - cada slot vai para a visão com o PROMPT EDITORIAL oficial (não só o
      critério genérico), então a escolha respeita a intenção de INTRO, HERO,
      FORM, ANATOMY, ARCHETYPE, SENSORY, FUNCTION, FRAME, SUBSTYLEs e FINAL;
    - no modo 'substituir', as escolhas anteriores do slot são arquivadas em
      _ex-FINAL (nada é apagado) antes da nova cópia entrar no FINAL.
    """
    from editorial_prompts import build_prompt

    folder = editorial.resolve_aesthetic_folder(root, name)
    destination, slots = editorial.curated_inventory(folder, name, create=not dry_run)
    entry = editorial.taxonomy_entry(name)

    pool: dict[str, pathlib.Path] = {}
    for caminho in editorial.candidate_images(folder, name):
        pool[str(caminho)] = caminho
    ex_final = folder / PASTA_EX_FINAL
    if incluir_ex_final and ex_final.is_dir():
        for caminho in ex_final.rglob("*"):
            if caminho.is_file() and caminho.suffix.lower() in editorial.IMG_EXTS:
                pool[str(caminho)] = caminho
    candidatos = sorted(pool.values(), key=_sharpness, reverse=True)[: max(0, limit)]

    paleta = ", ".join(entry["paleta"][:4])
    slots_para_auditoria = []
    for slot in slots:
        vazio = not slot["preenchido"] and not slot["conflitos"]
        substituivel = modo == "substituir" and slot["preenchido"]
        if vazio or substituivel:
            slots_para_auditoria.append({
                **slot,
                "prompt": build_prompt(entry["nome"], slot["slot_name"], paleta, entry["archetype"], slot.get("substyle"), entry["descricao"]),
            })

    auditoria: list[dict[str, Any]] = []
    movimentos: list[dict[str, Any]] = []
    for candidato in candidatos:
        if not slots_para_auditoria:
            break
        try:
            resultado = await audit(candidato, slots_para_auditoria, criterion)
        except Exception as erro:
            auditoria.append({"arquivo": str(candidato), "aprovado": False, "erro": str(erro)[:300]})
            continue
        auditoria.append({"arquivo": str(candidato), **resultado})
        slot_index = resultado.get("slot_index")
        if not (
            resultado.get("aprovado")
            and float(resultado.get("confianca") or 0) >= 0.8
            and isinstance(slot_index, int)
        ):
            continue
        slot = next((s for s in slots if s["index"] == slot_index), None)
        if slot is None:
            continue
        if not dry_run:
            arquivos_atuais = editorial.find_slot_files(destination, slot) if slot["preenchido"] else []
            if any(arquivo_atual.resolve() == candidato.resolve() for arquivo_atual in arquivos_atuais):
                # A candidata aprovada JÁ é a imagem atual do slot — ignore-a e
                # mantenha o slot disponível para candidatas melhores; arquivar
                # e recopiar o mesmo arquivo seria um ciclo sem sentido.
                continue
            if slot["preenchido"]:
                for arquivo_atual in arquivos_atuais:
                    destino_arquivo = _arquivar_em_ex_final(destination, arquivo_atual)
                    movimentos.append({"de": str(arquivo_atual), "para": str(destino_arquivo)})
            if not (destination / f"{slot['nome_seo']}{candidato.suffix.lower()}").exists():
                editorial.copy_selected_image(candidato, destination, slot)
        slots_para_auditoria = [s for s in slots_para_auditoria if s["index"] != slot_index]

    _, final_slots = editorial.curated_inventory(folder, name)
    faltantes = [slot for slot in final_slots if not slot["preenchido"] and not slot["conflitos"]]
    report = {
        "estetica": entry["nome"],
        "pasta_final": str(destination),
        "dry_run": dry_run,
        "modo": modo,
        "incluir_ex_final": incluir_ex_final,
        "candidatas_avaliadas": len(auditoria),
        "slots_total": len(final_slots),
        "slots_preenchidos": len(final_slots) - len(faltantes),
        "completa": not faltantes and not any(len(slot["conflitos"]) > 1 for slot in final_slots),
        "slots_faltantes": [{"index": slot["index"], "slot": slot["slot_name"]} for slot in faltantes],
        "conflitos": [{"slot": slot["slot_name"], "arquivos": slot["conflitos"]} for slot in final_slots if len(slot["conflitos"]) > 1],
        "auditoria": auditoria,
        "movimentos_para_ex_final": movimentos,
    }
    if not dry_run:
        editorial.write_manifest(destination, name, report)
    return report
