"""Gemini-native image generation. No retired Imagen predict endpoints."""
from __future__ import annotations
import asyncio
import mimetypes
import pathlib
import random
from typing import Any, Callable

DEFAULT_MODEL = "gemini-3.1-flash-image"
# "gemini-2.5-flash-image-preview" e "gemini-2.0-flash-exp" só existem no
# catálogo da Gemini Developer API (generativelanguage); o Vertex AI Express
# devolve 404 NOT_FOUND para ambos — confirmado via chamada real em
# aiplatform.googleapis.com/.../publishers/google/models/<modelo>. Só estes
# três respondem no Vertex Express com a chave atual.
IMAGE_MODELS = [DEFAULT_MODEL, "gemini-3-pro-image", "gemini-2.5-flash-image"]

# "4:5" (retrato) é o formato editorial padrão da enciclopédia; "16:9"
# (horizontal) é a opção adicional pedida para slots onde a composição
# pede paisagem em vez de retrato.
DEFAULT_ASPECT_RATIO = "4:5"
ASPECT_RATIOS = [DEFAULT_ASPECT_RATIO, "16:9"]


def generate_image(prompt: str, output: pathlib.Path, model: str = DEFAULT_MODEL, references: list[pathlib.Path] | None = None, aspect_ratio: str = DEFAULT_ASPECT_RATIO) -> pathlib.Path:
    if model not in IMAGE_MODELS:
        raise ValueError(f"Modelo Gemini de imagem não suportado: {model}")
    if aspect_ratio not in ASPECT_RATIOS:
        raise ValueError(f"Formato de imagem não suportado: {aspect_ratio}")
    from google.genai import types
    from lib.env_loader import load_env
    from tools.google_credentials import get_genai_client
    load_env()
    client = get_genai_client()
    contents: list[Any] = [prompt]
    for path in references or []:
        if path.is_file():
            contents.append(types.Part.from_bytes(data=path.read_bytes(), mime_type=mimetypes.guess_type(path.name)[0] or "image/png"))
    response = client.models.generate_content(model=model, contents=contents, config=types.GenerateContentConfig(image_config=types.ImageConfig(aspect_ratio=aspect_ratio)))
    for candidate in response.candidates or []:
        for part in candidate.content.parts or []:
            inline = getattr(part, "inline_data", None)
            if inline and inline.data:
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(inline.data)
                return output
    raise RuntimeError(f"{model} respondeu sem dados de imagem; nenhum arquivo foi criado")


async def generate_missing_slots(slots: list[dict[str, Any]], destination: pathlib.Path, model: str = DEFAULT_MODEL, references: list[pathlib.Path] | None = None, progress: Callable[[dict[str, Any]], None] | None = None, max_retries: int = 3, aspect_ratio: str = DEFAULT_ASPECT_RATIO) -> dict[str, Any]:
    import aesthetics_pipeline as editorial
    generated, failed, skipped = [], [], []
    for slot in slots:
        expected = destination / f"{slot['nome_seo']}.png"
        # Matches by slot_pattern (find_slot_files), the same rule the rest of
        # the pipeline uses — not just the exact canonical filename. The caller's
        # "missing" list can go stale for a long-running range job, and a slot
        # the user filled meanwhile via mover_slot (drag-and-drop) often carries
        # a " - 2" variant suffix or a legacy name instead of the bare nome_seo;
        # checking only the exact name missed that and generated a redundant
        # duplicate straight into an already-filled slot.
        if editorial.find_slot_files(destination, slot):
            skipped.append(slot["slot_name"])
            continue
        for attempt in range(max_retries):
            try:
                await asyncio.to_thread(generate_image, slot["prompt"], expected, model, references, aspect_ratio)
                generated.append({"slot": slot["slot_name"], "arquivo": expected.name})
                if progress:
                    progress({"status": "gerado", "slot": slot["slot_name"], "arquivo": expected.name})
                break
            except Exception as error:
                if attempt + 1 < max_retries and any(code in str(error).lower() for code in ("429", "500", "503", "timeout", "unavailable")):
                    await asyncio.sleep(min(8 * 2 ** attempt + random.random(), 45))
                    continue
                failed.append({"slot": slot["slot_name"], "erro": str(error)[:1000]})
                if progress:
                    progress({"status": "erro", "slot": slot["slot_name"], "erro": str(error)[:1000]})
                break
        await asyncio.sleep(1)
    return {"geradas": generated, "falhas": failed, "existentes": skipped, "modelo": model}
