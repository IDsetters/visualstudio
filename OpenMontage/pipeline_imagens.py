import os
import re
import json
import shutil
import pathlib
from pathlib import Path
import subprocess
import asyncio
import time
import mimetypes
import base64
import hashlib
import io
import math
import textwrap
import uuid
import webbrowser
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, date
from urllib.parse import urlsplit
from typing import Awaitable, Callable, Literal
import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, BackgroundTasks, Request, Form, File, UploadFile, Query
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AliasChoices, BaseModel, Field, field_validator, ValidationError
from typing import Optional, List, Dict, Any
from PIL import Image, ImageDraw, ImageOps
import aesthetics_pipeline as editorial
import editorial_prompts
import saneamento
from gemini_image_generator import (
    IMAGE_MODELS,
    DEFAULT_MODEL as DEFAULT_IMAGE_MODEL,
    ASPECT_RATIOS as IMAGE_ASPECT_RATIOS,
    DEFAULT_ASPECT_RATIO as DEFAULT_IMAGE_ASPECT_RATIO,
)
from generators.flux import gerar_flux
from generators.kittl_automation import gerar_kittl
from generators.midjourney_web import gerar_midjourney as gerar_midjourney_web
from lib.env_loader import load_env

try:
    from openai import AsyncOpenAI
except ImportError:  # tests monkeypatch pipeline_imagens.AsyncOpenAI regardless
    AsyncOpenAI = None

# .env was never actually loaded anywhere in this file — every os.getenv()
# call (NOTION_TOKEN, LLM_BASE_URL, etc.) was silently returning None in the
# real app the whole time; only ad-hoc manual-parsing test scripts "worked".
# Must run before any os.getenv() call below, so this import-time call.
load_env()
load_dotenv()


@asynccontextmanager
async def _app_lifespan(_app: FastAPI):
    if os.getenv("IDSTUDIO_AUTO_OPEN_BROWSER", "true").lower() in {"1", "true", "yes"}:
        # O launcher (Iniciar_IDstudio.bat) exporta IDSTUDIO_URL com a porta
        # correta (8080); sem ele vale o default histórico do app (8000).
        webbrowser.open(os.getenv("IDSTUDIO_URL", "http://127.0.0.1:8000"))
    yield


IMG_EXTS = {".png", ".jpg", ".jpeg", ".webp"}

app = FastAPI(title="IDstudio - Creative Engine", version="2.0.0", lifespan=_app_lifespan)

# Created on import (not only under __main__) because the real launcher runs
# "python -m uvicorn pipeline_imagens:app", which never hits __main__ — leaving
# jobs/ missing and crashing the first /gerar-video call.
pathlib.Path("jobs").mkdir(exist_ok=True)
pathlib.Path("browser_profiles").mkdir(exist_ok=True)

# ============================================================================
# DYNAMIC SLOT SYSTEM — 8 fixed slots (0..7) + one IMG-SUBSTYLE per substyle
# actually found in 1001aesthetics_taxonomy.txt (never hardcoded) + IMG-FINAL.
# "A cor não se escreve em hex: entra como matéria" — 4-color physical material rules.
# ============================================================================

FIXED_SLOT_ORDER = [
    "IMG-INTRO", "IMG-HERO", "IMG-FORM", "IMG-ANATOMY",
    "IMG-ARCHETYPE", "IMG-SENSORY", "IMG-FUNCTION", "IMG-FRAME",
]

SLOT_PROMPT_TEMPLATES = {
    "IMG-INTRO": "[IMG-INTRO] Stylized title card for {estetica} aesthetic: the name \"{estetica}\" rendered as elegant editorial typography beside a single symbolic emblem that captures the aesthetic's core idea, 4 harmonious colors ({cores}) as tangible physical materials — silk, wool, brushed brass, leather grain. Clean flat background suitable for animation (title + emblem clearly separable), no mockup, no extra text",
    "IMG-HERO": "[IMG-HERO] Full-body hero editorial look in {estetica} aesthetic, 4 harmonious colors ({cores}) rendered as tangible physical fabrics and textures: silk chiffon catching light, heavy wool with visible weave, brushed brass hardware with patina, aged leather with grain. Architectural studio lighting, 85mm lens, ultra-detailed fashion photography, no text, no watermark",
    "IMG-FORM": "[IMG-FORM] Formal structural study of {estetica} aesthetic's visual DNA, 4 harmonious colors ({cores}) expressed as layered tailoring and sculptural silhouette: structured wool coat, silk lining visible at cuff, brass buckles with oxidation, leather sole texture. Crisp dramatic shadows, editorial magazine cover quality, no text",
    "IMG-ANATOMY": "[IMG-ANATOMY] Close-up garment construction and tactile material study of {estetica} aesthetic, 4 harmonious colors ({cores}) in weave, hardware, and stitching: hand-rolled hem showing silk threads, brass snap with knurled detail, leather piping, wool melton texture. Macro fashion photography, soft directional light, no text",
    "IMG-ARCHETYPE": "[IMG-ARCHETYPE] Iconic silhouette portrait embodying the core archetype of {estetica} aesthetic, 4 harmonious colors ({cores}): draped silk cascade, tailored wool shoulder, brass jewelry weight, leather belt creasing. Poised editorial expression, clean minimalist backdrop, medium format film grain, no text",
    "IMG-SENSORY": "[IMG-SENSORY] Atmospheric sensory detail shot in {estetica} aesthetic, 4 harmonious colors ({cores}) interacting with natural sunlight, glass, skin, and organic surfaces: silk catching prismatic light through glass, wool fibers backlit, brass warming against skin, leather absorbing ambient glow. Shallow depth of field, high-fashion still life, no text",
    "IMG-FUNCTION": "[IMG-FUNCTION] Utilitarian movement and functional layering in {estetica} aesthetic, 4 harmonious colors ({cores}): wool field jacket with brass snap closures, silk scarf knotted at neck, leather utility belt, cotton blend. Candid editorial motion blur, urban architectural setting, 50mm lens, no text",
    "IMG-FRAME": "[IMG-FRAME] Symmetrical framed composition in {estetica} aesthetic, 4 harmonious colors ({cores}) balanced across foreground and background geometry: silk panel draped on architectural form, wool textile folded with precision, brass elements aligning to grid, leather bound edges. Gallery-grade fashion campaign lighting, no text",
    "IMG-SUBSTYLE": "[IMG-SUBSTYLE {substyle}] Avant-garde interpretation of the \"{substyle}\" substyle within {estetica} aesthetic, 4 harmonious colors ({cores}), experimental proportions and textures true to this specific substyle: deconstructed silk panels, wool felt sculptural forms, oxidized brass chain details, raw-edge leather straps. High-contrast studio strobe, no text",
    "IMG-FINAL": "[IMG-FINAL] Closing signature tableau of {estetica} aesthetic, 4 harmonious colors ({cores}) unified in a cohesive luxury editorial scene: silk-wool-leather-brass harmony, timeless composition, 8k resolution, no text",
}

_TAXONOMIA_CACHE: Dict[str, Dict[str, Any]] = {}

def _carregar_taxonomia() -> Dict[str, Dict[str, Any]]:
    """Parses 1001aesthetics_taxonomy.txt once per process: {NOME_UPPER:
    {"numero", "substyles": [exact names, any count — never hardcoded],
    "notion_url"}}. Cached because the file is ~16k lines and every slot
    build (one per /curadoria folder) would otherwise re-read + re-parse it."""
    global _TAXONOMIA_CACHE
    if _TAXONOMIA_CACHE:
        return _TAXONOMIA_CACHE
    _TAXONOMIA_CACHE = editorial.load_taxonomy()
    return _TAXONOMIA_CACHE

def _cores_para_estetica(estetica: str, cores_override: Optional[str]) -> str:
    """4 physical-material colors for one aesthetic's prompts — never hex.
    An explicit override always wins; otherwise the first 4 named colors
    from that aesthetic's own official taxonomy palette (hex stripped), so
    each aesthetic gets its own materials instead of every aesthetic reusing
    the same generic placeholder. Falls back to DEFAULT_CORES only if the
    aesthetic isn't in the taxonomy or has no parsed palette."""
    if cores_override:
        return cores_override
    paleta = _carregar_taxonomia().get(estetica.upper(), {}).get("paleta") or []
    if len(paleta) >= 4:
        return ", ".join(paleta[:4])
    return DEFAULT_CORES

def _construir_slots(estetica: str, cores: Optional[str] = None) -> List[Dict[str, Any]]:
    return editorial.build_slots(estetica, cores)

def _slot_preenchido(pasta: pathlib.Path, nome_arquivo: str) -> bool:
    alvo = editorial.normalize_name(nome_arquivo)
    return any(editorial.normalize_name(f.stem).startswith(alvo) for f in pasta.iterdir() if f.is_file() and f.suffix.lower() in IMG_EXTS)

def _resolver_pasta_estetica(pasta_raiz: str, estetica: str) -> pathlib.Path:
    try:
        return editorial.resolve_aesthetic_folder(pasta_raiz, estetica)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

# ============================================================================
# DEFAULT 4-COLOR MATERIAL PALETTE (physical materials, not hex)
# ============================================================================

DEFAULT_CORES = "ivory silk, espresso wool, sage linen, brushed brass"


def _default_pasta_raiz() -> str:
    """Resolve o acervo das 1001 estéticas: AESTHETICS_ROOT do .env primeiro,
    depois o caminho real do acervo no D:, depois o fallback relativo do repo."""
    env_path = os.getenv("AESTHETICS_ROOT")
    if env_path and pathlib.Path(env_path).exists():
        return env_path
    acervo = pathlib.Path(r"D:\IDsetters\LIVRO 1 - MODA EXTRAORDINÁRIA\1001 ESTÉTICAS")
    if acervo.is_dir():
        return str(acervo)
    # Fallback to a relative path that works in the repo
    fallback = pathlib.Path("1001_ESTETICAS")
    if fallback.exists():
        return str(fallback.resolve())
    return str(pathlib.Path.cwd())

# ============================================================================
# LOCUS COORDINATE SYSTEM - 4 Axes for 1001 Aesthetics Mapping
# ============================================================================

LOCUS_AXES = {
    "SAGA": "Narrative depth / cultural memory",
    "TECHNIQUE": "Craft mastery / technical precision",
    "ETERNITY": "Timelessness / endurance beyond trend",
    "RESISTENCE": "Resistance / counter-culture / disruption",
    "SYNERGY": "Cross-disciplinary fusion / synthesis",
    "INTENTIONALITY": "Purpose-driven design / deliberate choice",
    "COHERENCE": "Internal consistency / unified vision",
    "ILLUMINATION": "Revelation / clarity / enlightenment",
    "EDITING": "Curation / reduction / refinement",
    "THEME": "Thematic focus / conceptual core",
    "MATTER": "Materiality / physical substance",
    "EMANATIO": "Emanation / radiance / outward flow",
    "EFFECT": "Impact / consequence / affective power",
    "NARRATIVE": "Storytelling / sequential meaning",
    "SYNTHESIS": "Integration / combinatorial emergence",
}

LOCUS_COORDINATES = {
    "GENESIS": {"ETERNITY": 1.0, "EDITING": 0.8, "SYNERGY": 0.0, "TECHNIQUE": 0.0},
    "FLUX": {"SYNERGY": 1.0, "TECHNIQUE": 0.9, "ETERNITY": 0.0, "EDITING": 0.0},
    "RESONANCE": {"SYNERGY": 0.9, "RESISTENCE": 0.0, "ETERNITY": 0.0, "TECHNIQUE": 0.0},
    "MATRIX": {"TECHNIQUE": 1.0, "INTEGRITY": 0.9, "SYNERGY": 0.0, "EDITING": 0.0},
    "VERTEX": {"TECHNIQUE": 0.9, "SYNERGY": 0.8, "ETERNITY": 0.0, "EDITING": 0.0},
    "EQUILIBRIUM": {"COHERENCE": 1.0, "SYNERGY": 0.8, "ETERNITY": 0.0, "TECHNIQUE": 0.0},
    "ZENITH": {"TECHNIQUE": 0.9, "INTENTIONALITY": 0.8, "ETERNITY": 0.0, "EDITING": 0.0},
    "INFINITY": {"ETERNITY": 1.0, "RESISTENCE": 0.7, "SYNERGY": 0.0, "TECHNIQUE": 0.0},
    "AXIOM": {"TECHNIQUE": 0.9, "COHERENCE": 0.8, "ETERNITY": 0.0, "EDITING": 0.0},
    "NEXUS": {"SYNERGY": 0.9, "SYNTHESIS": 0.8, "ETERNITY": 0.0, "TECHNIQUE": 0.0},
    "ANAMNESIS": {"ETERNITY": 0.9, "ILLUMINATION": 0.8, "SYNERGY": 0.0, "TECHNIQUE": 0.0},
    "ABSTRACT_ART": {"EDITING": 0.9, "THEME": 0.8, "ETERNITY": 0.0, "TECHNIQUE": 0.0},
    "ABSTRACT_EXPRESSIONISM": {"TECHNIQUE": 0.9, "RESISTENCE": 0.8, "ETERNITY": 0.0, "EDITING": 0.0},
    "ABSURDISM": {"SAGA": 0.8, "EMANATIO": 0.7, "ETERNITY": 0.0, "TECHNIQUE": 0.0},
    "ACADEMICISM": {"SAGA": 0.9, "TECHNIQUE": 0.8, "ETERNITY": 0.0, "EDITING": 0.0},
    "ACADIAN": {"NARRATIVE": 0.9, "MATTER": 0.8, "ETERNITY": 0.0, "TECHNIQUE": 0.0},
    "ADONISCORE": {"SAGA": 0.8, "TECHNIQUE": 0.9, "ETERNITY": 0.0, "EDITING": 0.0},
    "ADRENALINA": {"TECHNIQUE": 0.8, "EFFECT": 0.9, "ETERNITY": 0.0, "EDITING": 0.0},
    "AVENTUREIRA": {"SAGA": 0.9, "ILLUMINATION": 0.8, "ETERNITY": 0.0, "TECHNIQUE": 0.0},
    "PUBLICIDADE": {"SEMIOTICS": 0.9, "EFFECT": 0.8, "ETERNITY": 0.0, "TECHNIQUE": 0.0},
    "AEROPUNK": {"SAGA": 0.8, "NARRATIVE": 0.7, "ETERNITY": 0.0, "TECHNIQUE": 0.0},
    "ESTETICISMO": {"SAGA": 0.9, "ETERNITY": 0.8, "TECHNIQUE": 0.0, "EDITING": 0.0},
    "ETERICA": {"ILLUMINATION": 0.9, "ETERNITY": 0.8, "TECHNIQUE": 0.0, "EDITING": 0.0},
    "AFEGA": {"SAGA": 0.9, "ETERNITY": 0.8, "TECHNIQUE": 0.0, "EDITING": 0.0},
    "AFRO_BRASILEIRA": {"SAGA": 0.9, "ETERNITY": 0.8, "TECHNIQUE": 0.0, "EDITING": 0.0},
    "AFROCENTRICIDADE": {"SAGA": 0.9, "ETERNITY": 0.8, "TECHNIQUE": 0.0, "EDITING": 0.0},
}

TARGET_COUNT = 16
SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
LLM_BATCH_SIZE = 16
LLM_FINAL_BATCH_SIZE = 32
NOTION_SINGLE_UPLOAD_LIMIT = 20 * 1024 * 1024
CHECKPOINT_FILENAME = ".curadoria_status.json"
DEFAULT_CRITERION = (
    "Selecione imagens visualmente fortes, nítidas, coerentes entre si e "
    "adequadas para uma coleção editorial. Evite duplicatas, imagens borradas, "
    "com composição confusa ou marcas d'água."
)
REPO_ROOT = Path(__file__).resolve().parent
DEFAULT_INPUT_DIR = REPO_ROOT / "assets_teste"
MIDJOURNEY_ASPECT_RATIOS = {
    "1:1",
    "4:3",
    "3:2",
    "16:9",
    "21:9",
    "9:16",
    "2:3",
    "3:4",
    "4:5",
    "5:4",
}


@dataclass(frozen=True)
class ImageAsset:
    asset_id: str
    path: Path


class EagleUnavailableError(RuntimeError):
    """Raised when Eagle is unavailable or cannot serve the requested folder."""


def _validate_eagle_url(base_url: str) -> str:
    parsed = urlsplit(base_url)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
        or parsed.port != 41595
    ):
        raise ValueError("EAGLE_API_BASE_URL must use local HTTP on port 41595")
    return base_url.rstrip("/")


async def _eagle_data(
    client: httpx.AsyncClient,
    endpoint: str,
    params: dict[str, str | int] | None = None,
) -> object:
    response = await client.get(endpoint, params=params)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("status") != "success":
        raise EagleUnavailableError(f"Eagle returned an unsuccessful response for {endpoint}")
    return payload.get("data")


def _find_folder_id(folders: list[dict], folder_name: str) -> str | None:
    for folder in folders:
        if folder.get("name") == folder_name:
            return folder.get("id")
        children = folder.get("children", [])
        if isinstance(children, list):
            found = _find_folder_id(children, folder_name)
            if found:
                return found
    return None


async def _read_eagle_folder(folder_name: str) -> list[Path]:
    base_url = _validate_eagle_url(
        os.environ.get("EAGLE_API_BASE_URL", "http://127.0.0.1:41595")
    )
    async with httpx.AsyncClient(base_url=base_url, timeout=4.0) as client:
        folders = await _eagle_data(client, "/api/folder/list")
        if not isinstance(folders, list):
            raise EagleUnavailableError("Eagle returned an invalid folder list")
        folder_id = _find_folder_id(folders, folder_name)
        if not folder_id:
            raise EagleUnavailableError(f"Eagle folder {folder_name!r} was not found")

        paths: list[Path] = []
        offset = 0
        page_size = 200
        while True:
            items = await _eagle_data(
                client,
                "/api/item/list",
                {"folders": folder_id, "limit": page_size, "offset": offset},
            )
            if not isinstance(items, list):
                raise EagleUnavailableError("Eagle returned an invalid item list")
            for item in items:
                if not isinstance(item, dict):
                    continue
                extension = f".{str(item.get('ext', '')).lower().lstrip('.')}"
                if extension not in SUPPORTED_EXTENSIONS:
                    continue
                item_id = item.get("id")
                if not item_id:
                    continue
                thumbnail = await _eagle_data(
                    client, "/api/item/thumbnail", {"id": str(item_id)}
                )
                if isinstance(thumbnail, str) and Path(thumbnail).is_file():
                    paths.append(Path(thumbnail))

            if len(items) < page_size:
                break
            offset += len(items)
        return paths


def _read_local_folder(folder: Path, recursive: bool = True) -> list[Path]:
    if not folder.is_dir():
        raise FileNotFoundError(f"Local image folder does not exist: {folder}")
    candidates = folder.rglob("*") if recursive else folder.iterdir()
    return sorted(
        path
        for path in candidates
        if path.is_file() and path.suffix.lower() in SUPPORTED_EXTENSIONS
    )


async def ler_imagens_eagle(
    folder_name: str,
    local_dir: Path,
    recursive_fallback: bool = True,
) -> list[Path]:
    """Read Eagle's local folder, falling back to assets_teste/ if unavailable."""
    try:
        eagle_paths = await _read_eagle_folder(folder_name)
        if eagle_paths:
            print(f"Eagle: {len(eagle_paths)} imagens encontradas em {folder_name!r}.")
            return eagle_paths
        print(f"Eagle: nenhuma imagem encontrada; usando {local_dir}.")
    except (httpx.HTTPError, EagleUnavailableError) as exc:
        print(f"Eagle indisponível ({exc}); usando a pasta local {local_dir}.")

    local_paths = _read_local_folder(local_dir, recursive=recursive_fallback)
    if not local_paths:
        raise FileNotFoundError(f"Nenhuma imagem JPG, PNG ou WebP encontrada em {local_dir}")
    print(f"Fallback local: {len(local_paths)} imagens encontradas.")
    return local_paths


def _thumbnail_as_base64(path: Path) -> str:
    with Image.open(path) as source:
        image = ImageOps.exif_transpose(source)
        image.thumbnail((512, 512))
        if "A" in image.getbands() or "transparency" in image.info:
            rgba = image.convert("RGBA")
            background = Image.new("RGBA", rgba.size, "white")
            background.alpha_composite(rgba)
            image = background.convert("RGB")
        else:
            image = image.convert("RGB")
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=80, optimize=True)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


async def _llm_select_batch(
    client: AsyncOpenAI,
    assets: list[ImageAsset],
    criterion: str,
    max_selected: int,
    model: str,
) -> list[ImageAsset]:
    content: list[dict] = []
    for asset in assets:
        image_data = await asyncio.to_thread(_thumbnail_as_base64, asset.path)
        content.extend(
            [
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:image/jpeg;base64,{image_data}",
                        "detail": "low",
                    },
                },
                {"type": "text", "text": f"Imagem {asset.asset_id}: {asset.path.name}"},
            ]
        )

    content.append(
        {
            "type": "text",
            "text": (
                "Avalie as imagens acima segundo este critério:\n"
                f"{criterion}\n\n"
                f"Escolha no máximo {max_selected} imagens. Responda somente com "
                'JSON válido neste formato: {"selected": ["img_0001"]}. Use '
                "apenas os IDs apresentados e mantenha a ordem de preferência. "
                "Se nenhuma imagem atender ao critério, retorne uma lista vazia."
            ),
        }
    )
    response = await client.chat.completions.create(
        model=model,
        max_tokens=1200,
        messages=[{"role": "user", "content": content}],
    )

    response_text = response.choices[0].message.content
    if not isinstance(response_text, str):
        raise ValueError("The LLM proxy did not return a text selection")
    json_start = response_text.find("{")
    if json_start < 0:
        raise ValueError("The LLM proxy did not return the required JSON selection")
    try:
        result, _ = json.JSONDecoder().raw_decode(response_text[json_start:])
    except json.JSONDecodeError as exc:
        raise ValueError("The LLM proxy returned invalid JSON for its image selection") from exc

    selected_ids = result.get("selected") if isinstance(result, dict) else None
    if not isinstance(selected_ids, list) or not all(
        isinstance(asset_id, str) for asset_id in selected_ids
    ):
        raise ValueError("LLM response must contain a string array named 'selected'")

    available = {asset.asset_id: asset for asset in assets}
    if any(asset_id not in available for asset_id in selected_ids):
        raise ValueError("LLM selected an image ID that was not sent in this request")
    if len(set(selected_ids)) != len(selected_ids):
        raise ValueError("LLM returned duplicate image IDs")
    if len(selected_ids) > max_selected:
        raise ValueError("LLM selected more images than requested")
    return [available[asset_id] for asset_id in selected_ids]


async def selecionar_imagens(
    paths: list[Path],
    criterio: str,
    target_count: int = TARGET_COUNT,
) -> list[ImageAsset]:
    """Use a local OpenAI-compatible vision model to curate images."""
    if not paths:
        return []
    if not criterio.strip():
        raise ValueError("The curation criterion must not be empty")
    api_key, base_url, model = _local_llm_settings()

    assets = [
        ImageAsset(asset_id=f"img_{index:04d}", path=path)
        for index, path in enumerate(paths, start=1)
    ]
    async with AsyncOpenAI(api_key=api_key, base_url=base_url) as client:
        candidates = assets
        while len(candidates) > LLM_FINAL_BATCH_SIZE:
            next_candidates: list[ImageAsset] = []
            total = len(candidates)
            for start in range(0, total, LLM_BATCH_SIZE):
                batch = candidates[start : start + LLM_BATCH_SIZE]
                quota = min(
                    len(batch),
                    max(1, math.ceil(target_count * len(batch) / total)),
                )
                next_candidates.extend(
                    await _llm_select_batch(client, batch, criterio, quota, model)
                )
            if len(next_candidates) >= len(candidates):
                raise RuntimeError("LLM curation did not reduce the large image set")
            candidates = next_candidates

        return await _llm_select_batch(
            client,
            candidates,
            criterio,
            min(target_count, len(candidates)),
            model,
        )


def _local_llm_settings() -> tuple[str, str, str]:
    base_url = os.environ.get("LLM_BASE_URL", "http://127.0.0.1:8080/v1").strip()
    if not base_url.startswith(("http://", "https://")):
        raise ValueError("LLM_BASE_URL must be an HTTP(S) URL")
    api_key = os.environ.get("LLM_API_KEY", "").strip() or "sk-dummy-key"
    model = os.environ.get("LLM_MODEL", "").strip()
    if not model:
        raise RuntimeError("Set LLM_MODEL to a model served by the local proxy")
    return api_key, base_url, model


async def expandir_direcao_visual_midjourney(
    direcao_visual: str,
    quantidade: int = 1,
) -> list[str]:
    """Ask the local LLM for validated Midjourney prompt variants."""
    if not direcao_visual.strip():
        raise ValueError("The visual direction must not be empty")
    if not 1 <= quantidade <= TARGET_COUNT:
        raise ValueError(f"Midjourney prompt count must be between 1 and {TARGET_COUNT}")

    api_key, base_url, model = _local_llm_settings()
    request_text = (
        f"Transforme esta direção de arte em exatamente {quantidade} prompts "
        "distintos para geração no Midjourney. Priorize técnicas visuais, "
        "elementos e princípios de design que comuniquem a intenção; não reduza "
        "a proposta a um rótulo de estilo. Quando houver narrativa, explore "
        "ponto de partida, virada e ideia que permanece. Descreva hierarquia, "
        "ponto de entrada do olhar, ritmo e metáfora visual como escolhas para "
        "o diretor experimentar; não declare efeitos universais sobre emoções "
        "ou respostas neuropsicológicas:\n"
        f"{direcao_visual}\n\n"
        "Responda somente com JSON válido no formato "
        '{"variations":[{"prompt":"descrição visual","sref":null,'
        '"stylize":100,"ar":"3:2"}]}. '
        "Cada prompt deve descrever conteúdo "
        "visual específico, sem incluir parâmetros --. Use sref null se a "
        "direção não fornecer uma referência de estilo conhecida; não invente "
        "códigos. Caso use sref, informe um código numérico ou URL HTTPS. "
        "stylize deve ser um inteiro de 0 a 1000. ar deve ser um destes valores: "
        + ", ".join(sorted(MIDJOURNEY_ASPECT_RATIOS))
        + "."
    )
    async with AsyncOpenAI(api_key=api_key, base_url=base_url) as client:
        response = await client.chat.completions.create(
            model=model,
            max_tokens=max(1200, quantidade * 180),
            messages=[{"role": "user", "content": request_text}],
        )

    response_text = response.choices[0].message.content
    if not isinstance(response_text, str):
        raise ValueError("The local LLM did not return Midjourney prompt text")
    json_start = response_text.find("{")
    if json_start < 0:
        raise ValueError("The local LLM did not return JSON prompt variations")
    try:
        result, _ = json.JSONDecoder().raw_decode(response_text[json_start:])
    except json.JSONDecodeError as exc:
        raise ValueError("The local LLM returned invalid Midjourney prompt JSON") from exc

    variations = result.get("variations") if isinstance(result, dict) else None
    if not isinstance(variations, list) or len(variations) != quantidade:
        raise ValueError(f"The local LLM must return exactly {quantidade} variations")

    prompts = []
    for variation in variations:
        if not isinstance(variation, dict):
            raise ValueError("Each Midjourney variation must be a JSON object")
        prompt = variation.get("prompt")
        sref = variation.get("sref")
        stylize = variation.get("stylize")
        aspect_ratio = variation.get("ar")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Each Midjourney variation needs a non-empty prompt")
        if re.search(r"--[A-Za-z][A-Za-z0-9-]*", prompt):
            raise ValueError("LLM prompt text must not contain raw style parameters")
        if sref is not None:
            if isinstance(sref, int) and not isinstance(sref, bool):
                sref = str(sref)
            if not isinstance(sref, str) or not (
                sref.isdecimal()
                or (
                    urlsplit(sref).scheme == "https"
                    and bool(urlsplit(sref).hostname)
                    and not urlsplit(sref).username
                    and not urlsplit(sref).password
                )
            ):
                raise ValueError("Midjourney sref must be null, numeric, or an HTTPS URL")
        if type(stylize) is not int or not 0 <= stylize <= 1000:
            raise ValueError("Midjourney stylize must be an integer from 0 to 1000")
        if (
            not isinstance(aspect_ratio, str)
            or aspect_ratio not in MIDJOURNEY_ASPECT_RATIOS
        ):
            raise ValueError("LLM returned an unsupported Midjourney aspect ratio")

        parameters = []
        if sref is not None:
            parameters.append(f"--sref {sref}")
        parameters.extend((f"--stylize {stylize}", f"--ar {aspect_ratio}"))
        prompts.append(f"{prompt.strip()} {' '.join(parameters)}")
    return prompts


async def expandir_estetica_midjourney(
    estetica: str,
    quantidade: int = 1,
) -> list[str]:
    """Compatibility wrapper for callers using the original aesthetic name."""
    return await expandir_direcao_visual_midjourney(estetica, quantidade)


def _write_mock_image(provider: str, prompt: str, destination: Path) -> Path:
    digest = hashlib.sha256(f"{provider}:{prompt}".encode("utf-8")).digest()
    background = tuple(40 + value % 150 for value in digest[:3])
    image = Image.new("RGB", (1024, 1024), background)
    draw = ImageDraw.Draw(image)
    draw.rectangle((48, 48, 976, 976), outline="white", width=4)
    label = f"MOCK - {provider}\n\n" + textwrap.fill(prompt, width=38)
    draw.multiline_text((88, 88), label, fill="white", spacing=18)
    destination.parent.mkdir(parents=True, exist_ok=True)
    image.save(destination, format="PNG")
    return destination


async def _gerar_mock(provider: str, prompt: str, destination: Path) -> Path:
    print(f"[MOCK {provider}] Simulando geração: {prompt[:100]}")
    return await asyncio.to_thread(_write_mock_image, provider, prompt, destination)


async def gerar_higgsfield(prompt: str, destination: Path) -> Path:
    return await _gerar_mock("Higgsfield", prompt, destination)


async def gerar_imagens(
    deficit: int,
    criterio: str,
    output_dir: Path,
    reference_image: Path | None = None,
    reference_url: str | None = None,
) -> list[Path]:
    """Fill missing slots using the configured generator or local mocks."""
    if deficit < 0:
        raise ValueError("Image deficit cannot be negative")
    if deficit == 0:
        return []

    provider = os.environ.get("IMAGE_GENERATION_PROVIDER", "auto").strip().lower()
    if provider == "auto":
        provider = (
            "flux"
            if (
                os.environ.get("FAL_KEY")
                or os.environ.get("FAL_AI_API_KEY")
                or os.environ.get("BFL_API_KEY")
            )
            else "mock"
        )

    if provider == "midjourney":
        configured_reference = os.environ.get(
            "MIDJOURNEY_REFERENCE_IMAGE_PATH", ""
        ).strip()
        if reference_image is None and configured_reference:
            reference_image = Path(configured_reference).expanduser()
        if reference_image is not None and not reference_image.is_file():
            raise FileNotFoundError(
                f"Midjourney reference image not found: {reference_image}"
            )
        if reference_url is None:
            reference_url = (
                os.environ.get("MIDJOURNEY_REFERENCE_IMAGE_URL", "").strip() or None
            )
        if reference_url:
            _validate_midjourney_reference_url(reference_url)
        prompts = await expandir_direcao_visual_midjourney(criterio, deficit)
    else:
        prompts = [
            (
                f"Imagem {index + 1} de {deficit}. "
                f"Use this curation criterion as the creative direction: {criterio}"
            )
            for index in range(deficit)
        ]

    jobs = []
    for index in range(deficit):
        prompt = prompts[index]
        destination = output_dir / f"{provider}_{index + 1:02d}.png"
        if provider == "flux":
            jobs.append(gerar_flux(prompt, destination))
        elif provider in {"gemini", "google"}:
            from gemini_image_generator import generate_image
            jobs.append(asyncio.to_thread(generate_image, prompt, destination))
        elif provider == "kittl":
            jobs.append(gerar_kittl(prompt, destination))
        elif provider == "midjourney":
            jobs.append(
                gerar_midjourney_web(
                    prompt,
                    destination,
                    reference_image=reference_image,
                    reference_url=reference_url,
                )
            )
        elif provider == "mock":
            mock_providers = ("Higgsfield", "Kittl", "Midjourney")
            mock_provider = mock_providers[index % len(mock_providers)]
            jobs.append(_gerar_mock(mock_provider, prompt, destination))
        else:
            raise ValueError(
                "IMAGE_GENERATION_PROVIDER must be auto, flux, gemini, google, "
                "kittl, mock, or midjourney"
            )
    return list(await asyncio.gather(*jobs))


def _webp_encode_method() -> int:
    """Velocidade de codificação WebP (0 = mais rápido … 6 = compressão máxima).

    Configurável por ``WEBP_ENCODE_METHOD`` no .env. O padrão é 4 — o default
    do libwebp: praticamente a mesma qualidade visual do 6 (qualidade é
    controlada separadamente por ``quality=``) com uma fração do tempo de
    CPU, o que domina a conversão em lote das 1001 estéticas. Valores fora do
    intervalo válido do libwebp (0-6) são limitados; entradas inválidas caem
    no padrão sem quebrar o lote.
    """
    bruto = (os.getenv("WEBP_ENCODE_METHOD") or "").strip()
    try:
        metodo = int(bruto) if bruto else 4
    except ValueError:
        metodo = 4
    return max(0, min(6, metodo))


def _convert_one_to_webp(source_path: Path, destination: Path) -> Path:
    with Image.open(source_path) as source:
        image = ImageOps.exif_transpose(source)
        image.thumbnail((1600, 1600))
        if "A" in image.getbands() or "transparency" in image.info:
            image = image.convert("RGBA")
        else:
            image = image.convert("RGB")
        destination.parent.mkdir(parents=True, exist_ok=True)
        image.save(destination, format="WEBP", quality=84, method=_webp_encode_method())
    return destination


async def converter_webp(paths: list[Path], output_dir: Path) -> list[Path]:
    """Convert each selected/generated image to a size-limited WebP file."""
    output_dir.mkdir(parents=True, exist_ok=True)
    jobs = []
    for index, path in enumerate(paths, start=1):
        clean_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", path.stem).strip("._")
        destination = output_dir / f"{index:02d}_{clean_stem or 'image'}.webp"
        jobs.append(asyncio.to_thread(_convert_one_to_webp, path, destination))
    return list(await asyncio.gather(*jobs))


async def publicar_colecao_notion(
    webp_paths: list[Path],
    title: str,
    database_id: str = "",
    parent_page_id: str = "",
) -> str:
    """Upload WebP files to Notion and publish them as image blocks on a page."""
    token = os.environ.get("NOTION_TOKEN", "").strip()
    database_id = database_id.strip()
    parent_page_id = parent_page_id.strip()
    if not token:
        raise RuntimeError("NOTION_TOKEN is required to publish to Notion")
    if not database_id and not parent_page_id:
        raise RuntimeError("Set NOTION_DATABASE_ID or NOTION_PARENT_PAGE_ID")
    if not webp_paths:
        raise ValueError("Cannot publish an empty image collection")

    title_property = os.environ.get("NOTION_TITLE_PROPERTY", "Name").strip()
    if database_id and not title_property:
        raise ValueError("NOTION_TITLE_PROPERTY cannot be empty for a database")
    api_version = os.environ.get("NOTION_API_VERSION", "2026-03-11").strip()
    headers = {
        "Authorization": f"Bearer {token}",
        "Notion-Version": api_version,
        "Accept": "application/json",
    }
    interval = float(os.environ.get("NOTION_MIN_REQUEST_INTERVAL_SECONDS", "0.4"))
    if interval < 0:
        raise ValueError("NOTION_MIN_REQUEST_INTERVAL_SECONDS must be non-negative")
    try:
        max_image_bytes = int(
            os.environ.get("NOTION_MAX_IMAGE_BYTES", str(5 * 1024 * 1024))
        )
    except ValueError as exc:
        raise ValueError("NOTION_MAX_IMAGE_BYTES must be an integer") from exc
    if not 0 < max_image_bytes <= NOTION_SINGLE_UPLOAD_LIMIT:
        raise ValueError("NOTION_MAX_IMAGE_BYTES must be between 1 and 20 MiB")

    loop = asyncio.get_running_loop()
    last_request_at = 0.0
    async with httpx.AsyncClient(base_url="https://api.notion.com/v1", timeout=60.0) as client:

        async def notion_request(method: str, endpoint: str, **kwargs) -> httpx.Response:
            nonlocal last_request_at
            delay = interval - (loop.time() - last_request_at)
            if delay > 0:
                await asyncio.sleep(delay)
            last_request_at = loop.time()
            response = await client.request(method, endpoint, **kwargs)
            if response.is_error:
                raise RuntimeError(
                    f"Notion request {method} {endpoint} failed with HTTP "
                    f"{response.status_code}: {response.text[:500]}"
                )
            return response

        file_upload_ids: list[str] = []
        for path in webp_paths:
            size = path.stat().st_size
            if size > max_image_bytes:
                raise ValueError(
                    f"{path} is larger than the configured "
                    f"{max_image_bytes / (1024 * 1024):g} MiB upload limit; "
                    "reduce its dimensions or quality before publishing"
                )
            create_response = await notion_request(
                "POST",
                "/file_uploads",
                headers={**headers, "Content-Type": "application/json"},
                json={
                    "mode": "single_part",
                    "filename": path.name,
                    "content_type": "image/webp",
                },
            )
            upload_id = create_response.json().get("id")
            if not upload_id:
                raise RuntimeError(f"Notion did not return an upload ID for {path.name}")

            image_bytes = await asyncio.to_thread(path.read_bytes)
            await notion_request(
                "POST",
                f"/file_uploads/{upload_id}/send",
                headers=headers,
                files={"file": (path.name, image_bytes, "image/webp")},
            )
            file_upload_ids.append(upload_id)

        if database_id:
            parent = {"database_id": database_id}
            properties = {
                title_property: {
                    "title": [{"type": "text", "text": {"content": title[:2000]}}]
                }
            }
        else:
            parent = {"page_id": parent_page_id}
            properties = {
                "title": {"title": [{"type": "text", "text": {"content": title[:2000]}}]}
            }

        children = [
            {
                "object": "block",
                "type": "image",
                "image": {
                    "type": "file_upload",
                    "file_upload": {"id": upload_id},
                },
            }
            for upload_id in file_upload_ids
        ]
        page_response = await notion_request(
            "POST",
            "/pages",
            headers={**headers, "Content-Type": "application/json"},
            json={
                "parent": parent,
                "properties": properties,
                "children": children,
            },
        )
    page = page_response.json()
    page_url = page.get("url")
    if not page_url:
        raise RuntimeError("Notion created the page but did not return its URL")
    return page_url


def _safe_path_segment(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._") or "folder"


def _validate_midjourney_reference_url(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise ValueError("Midjourney reference URLs must be public HTTPS URLs")
    return value


def _discover_local_image_folders(root: Path) -> list[Path]:
    if not root.is_dir():
        raise FileNotFoundError(f"Image input directory does not exist: {root}")
    directories = [root]
    directories.extend(path for path in root.rglob("*") if path.is_dir())
    image_folders = [
        folder
        for folder in directories
        if any(
            item.is_file() and item.suffix.lower() in SUPPORTED_EXTENSIONS
            for item in folder.iterdir()
        )
    ]
    return sorted(image_folders, key=lambda path: path.relative_to(root).as_posix())


def _write_checkpoint(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary_path.replace(path)
    finally:
        temporary_path.unlink(missing_ok=True)


async def executar_pipeline_pasta(
    folder_name: str,
    local_dir: Path,
    criterio: str,
    output_dir: Path,
    titulo: str,
    database_id: str = "",
    parent_page_id: str = "",
    dry_run: bool = False,
    read_eagle: bool = True,
    recursive_fallback: bool = True,
    output_key: str | None = None,
    reference_image: Path | None = None,
    reference_url: str | None = None,
    target_count: int | None = None,
) -> dict[str, object]:
    if target_count is None:
        target_count = TARGET_COUNT
    checkpoint_path = local_dir / CHECKPOINT_FILENAME
    if checkpoint_path.is_file():
        print(f"Pasta já processada; ignorando: {folder_name}")
        return {"status": "skipped", "folder": folder_name}
    _validar_configuracao_pipeline(
        dry_run=dry_run,
        database_id=database_id,
        parent_page_id=parent_page_id,
    )

    if read_eagle:
        paths = await ler_imagens_eagle(
            folder_name,
            local_dir,
            recursive_fallback=recursive_fallback,
        )
    else:
        paths = await asyncio.to_thread(
            _read_local_folder,
            local_dir,
            recursive_fallback,
        )
    if not paths:
        raise FileNotFoundError(f"No supported images found in {local_dir}")

    criterion = criterio.strip()
    selected = await selecionar_imagens(paths, criterion, target_count)
    deficit = target_count - len(selected)
    print(f"LLM local selecionou {len(selected)} imagens; déficit: {deficit}.")

    key = _safe_path_segment(output_key or folder_name)
    run_dir = output_dir / key / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    if (
        os.environ.get("IMAGE_GENERATION_PROVIDER", "auto").strip().lower()
        == "midjourney"
        and reference_image is None
        and selected
    ):
        reference_image = selected[0].path
    generated = await gerar_imagens(
        deficit,
        criterion,
        run_dir / "generated",
        reference_image=reference_image,
        reference_url=reference_url,
    )
    final_sources = [asset.path for asset in selected] + generated
    if len(final_sources) != target_count:
        raise RuntimeError(
            f"Expected {target_count} final images, received {len(final_sources)}"
        )
    webp_paths = await converter_webp(final_sources, run_dir / "webp")
    print(f"{len(webp_paths)} arquivos WebP salvos em {run_dir / 'webp'}.")

    if dry_run:
        print("Dry run: publicação no Notion ignorada.")
        return {
            "status": "dry_run",
            "folder": folder_name,
            "webp_count": len(webp_paths),
        }

    page_url = await publicar_notion(
        webp_paths,
        title=titulo,
        database_id=database_id,
        parent_page_id=parent_page_id,
    )
    checkpoint = {
        "status": "completed",
        "processed_at": datetime.now().astimezone().isoformat(),
        "folder": folder_name,
        "notion_url": page_url,
        "selected_count": len(selected),
        "generated_count": len(generated),
        "webp_count": len(webp_paths),
    }
    await asyncio.to_thread(_write_checkpoint, checkpoint_path, checkpoint)
    print(f"Publicado no Notion: {page_url}")
    return checkpoint


ProgressCallback = Callable[[dict[str, object]], Awaitable[None]]


def _validar_configuracao_pipeline(
    dry_run: bool,
    database_id: str = "",
    parent_page_id: str = "",
) -> None:
    model = os.environ.get("LLM_MODEL", "").strip()
    if not model:
        raise RuntimeError("Set LLM_MODEL to a vision-capable model served by the local proxy")
    base_url = os.environ.get("LLM_BASE_URL", "http://127.0.0.1:8080/v1").strip()
    if not base_url.startswith(("http://", "https://")):
        raise ValueError("LLM_BASE_URL must be an HTTP(S) URL")
    if dry_run:
        return
    if not os.environ.get("NOTION_TOKEN", "").strip():
        raise RuntimeError("NOTION_TOKEN is required to publish to Notion")
    if not (
        database_id.strip()
        or parent_page_id.strip()
        or os.environ.get("NOTION_DATABASE_ID", "").strip()
        or os.environ.get("NOTION_PARENT_PAGE_ID", "").strip()
    ):
        raise RuntimeError("Set NOTION_DATABASE_ID or NOTION_PARENT_PAGE_ID")
    if (
        database_id.strip() or os.environ.get("NOTION_DATABASE_ID", "").strip()
    ) and not os.environ.get("NOTION_TITLE_PROPERTY", "Name").strip():
        raise ValueError("NOTION_TITLE_PROPERTY cannot be empty for a database")


async def processar_pastas_locais(
    root: Path,
    criterio: str,
    output_dir: Path,
    titulo: str,
    database_id: str = "",
    parent_page_id: str = "",
    dry_run: bool = False,
    progress_callback: ProgressCallback | None = None,
    reference_image: Path | None = None,
    reference_url: str | None = None,
    target_count: int | None = None,
) -> dict[str, object]:
    if target_count is None:
        target_count = TARGET_COUNT
    load_env()
    folders = await asyncio.to_thread(_discover_local_image_folders, root)
    if not folders:
        raise FileNotFoundError(f"No image folders found under {root}")
    pending_folders = [
        folder
        for folder in folders
        if not (folder / CHECKPOINT_FILENAME).is_file()
    ]
    if pending_folders:
        _validar_configuracao_pipeline(
            dry_run=dry_run,
            database_id=database_id,
            parent_page_id=parent_page_id,
        )

    summary: dict[str, object] = {
        "total": len(folders),
        "completed": 0,
        "processed": 0,
        "skipped": 0,
        "failed": 0,
        "errors": [],
        "current_folder": None,
    }
    if progress_callback:
        await progress_callback(dict(summary))

    for folder in folders:
        folder_label = folder.relative_to(root).as_posix() or folder.name
        checkpoint_path = folder / CHECKPOINT_FILENAME
        if checkpoint_path.is_file():
            summary["skipped"] = int(summary["skipped"]) + 1
            summary["completed"] = int(summary["completed"]) + 1
            summary["current_folder"] = folder_label
            print(f"Pasta já processada; ignorando: {folder_label}")
        else:
            summary["current_folder"] = folder_label
            if progress_callback:
                await progress_callback(dict(summary))
            try:
                result = await executar_pipeline_pasta(
                    folder_name=folder_label,
                    local_dir=folder,
                    criterio=criterio,
                    output_dir=output_dir,
                    titulo=f"{titulo} - {folder_label}",
                    database_id=database_id,
                    parent_page_id=parent_page_id,
                    dry_run=dry_run,
                    read_eagle=False,
                    recursive_fallback=False,
                    output_key=folder_label,
                    reference_image=reference_image,
                    reference_url=reference_url,
                    target_count=target_count,
                )
                if result["status"] == "skipped":
                    summary["skipped"] = int(summary["skipped"]) + 1
                else:
                    summary["processed"] = int(summary["processed"]) + 1
                summary["completed"] = int(summary["completed"]) + 1
            except Exception as exc:
                errors = summary["errors"]
                assert isinstance(errors, list)
                errors.append(
                    {
                        "folder": folder_label,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                summary["failed"] = int(summary["failed"]) + 1
                summary["completed"] = int(summary["completed"]) + 1
                print(f"Falha ao processar {folder_label}: {type(exc).__name__}: {exc}")

        if progress_callback:
            await progress_callback(dict(summary))
    summary["current_folder"] = None
    return summary


# ============================================================================
# Request Models
# ============================================================================

class CuradoriaRequest(BaseModel):
    pasta_raiz: str = Field(default_factory=_default_pasta_raiz)
    criterio: str = "Rejeite defeitos anatômicos (mãos/dedos/rosto distorcidos), marca d'água, texto indesejado ou desfoque. Aprove apenas imagens nítidas e coerentes com a estética."
    meta: int = Field(default=20, ge=1, le=9999)
    cores: Optional[str] = None  # None -> auto: each aesthetic's own taxonomy palette
    usar_vision: bool = True
    start_nome: Optional[str] = None
    end_nome: Optional[str] = None
    dry_run: bool = False
    preencher_faltantes: bool = False
    modelo: str = DEFAULT_IMAGE_MODEL
    reference_url: Optional[str] = Field(default=None, max_length=2048)
    meta_imagens: int = Field(default=16, ge=1, le=16)

class ClonagemRequest(BaseModel):
    motor: Literal["midjourney", "kittl", "flux"] = "midjourney"
    imagem_base: str = ""
    prompt_molde: str = "Editorial photography in {estetica} style --ar 4:5"
    variacoes: List[str] = Field(default_factory=list, validation_alias=AliasChoices("variacoes", "esteticas"))
    cores: str = DEFAULT_CORES
    prompt_template: str = ""
    prompts: Optional[List[str]] = Field(default=None, max_length=1001)
    image_path: Optional[str] = Field(default=None, max_length=4096)
    image_data: Optional[str] = Field(default=None, max_length=28_000_000)

    @property
    def esteticas(self) -> List[str]:
        return self.variacoes

class ExploracaoDirecaoRequest(BaseModel):
    brief: str = Field(min_length=1, max_length=4000, validation_alias=AliasChoices("brief", "estetica"))
    quantidade: int = Field(default=5, ge=1, le=TARGET_COUNT)

DirecaoArteRequest = ClonagemRequest

class DirecaoRequest(BaseModel):
    conceito: str
    cores: str = DEFAULT_CORES
    usar_locus: bool = True

class VideoRequest(BaseModel):
    pasta: str = Field(default_factory=_default_pasta_raiz)
    formato: str = "9:16"
    duracao: int = 2
    fps: int = 30
    crf: int = 20
    transicao: str = "none"

class HiggsfieldQueueRequest(BaseModel):
    pasta_raiz: str = Field(default_factory=_default_pasta_raiz)
    estetica: Optional[str] = None
    start_nome: Optional[str] = None
    end_nome: Optional[str] = None
    cores: Optional[str] = None

class PastaEsteticaRequest(BaseModel):
    pasta_raiz: str = Field(default_factory=_default_pasta_raiz)

class LocusExplorerRequest(BaseModel):
    estetica: Optional[str] = None
    eixos: Optional[Dict[str, float]] = None
    raio: float = 0.15
    top_k: int = 10

class JobStatus(BaseModel):
    # update_job() sets per-stage extra attributes (pasta_raiz, conceito,
    # motor, etc.) that aren't declared fields — without "allow", pydantic v2
    # raises as soon as any job route calls update_job(), taking down every
    # job-based endpoint on its first request.
    model_config = {"extra": "allow"}

    job_id: str
    tipo: str
    status: str
    progresso: int = 0
    total: int = 0
    concluido_em: Optional[str] = None
    erro: Optional[str] = None
    resultado: Optional[Dict] = None

# ============================================================================
# In-memory job store (in production, use Redis or SQLite)
# ============================================================================

JOBS: Dict[str, JobStatus] = {}
curation_jobs: Dict[str, Dict[str, object]] = {}
REPO_ROOT = pathlib.Path(__file__).resolve().parent
OUTPUT_DIR = REPO_ROOT / "output" / "pipeline_imagens"
app.mount("/generated", StaticFiles(directory=OUTPUT_DIR, check_dir=False), name="generated")

def create_job(tipo: str, total: int = 0) -> str:
    job_id = f"{tipo}_{int(time.time() * 1000)}"
    JOBS[job_id] = JobStatus(job_id=job_id, tipo=tipo, status="iniciado", total=total)
    return job_id

def update_job(job_id: str, **kwargs):
    if job_id in JOBS:
        job = JOBS[job_id]
        for k, v in kwargs.items():
            setattr(job, k, v)
        if kwargs.get("status") == "concluido":
            job.concluido_em = datetime.now().isoformat()

# ============================================================================
# Static Files
# ============================================================================

if pathlib.Path("static").exists():
    app.mount("/static", StaticFiles(directory="static"), name="static")

@app.get("/")
async def serve_index():
    idx = pathlib.Path("static/index.html")
    if idx.exists():
        return FileResponse(idx)
    return HTMLResponse("<h1>IDstudio Online</h1><p>Arquivo static/index.html nao encontrado.</p>")

# ============================================================================
# TAB 00 - CONEXÕES & AUTH
# ============================================================================

INTEGRATIONS_STATE_PATH = pathlib.Path("integrations_state.json")

def _carregar_estado_integracoes() -> Dict[str, Any]:
    if INTEGRATIONS_STATE_PATH.exists():
        try:
            return json.loads(INTEGRATIONS_STATE_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
    return {}

def _atualizar_estado_servico(servico: str, **campos) -> Dict[str, Any]:
    """Persists verified auth state + timestamps to integrations_state.json
    so a restart doesn't lose the record of "this was confirmed working" —
    the browser profiles themselves were already never wiped (see
    _clear_stale_singleton_locks: it only ever removes the 3 Singleton*
    lock files, never cookies/Preferences/Local State), so this file is
    about remembering *that we verified it*, not about restoring the
    session data itself (which persists on disk regardless)."""
    estado = _carregar_estado_integracoes()
    atual = estado.get(servico, {})
    atual.update(campos)
    estado[servico] = atual
    INTEGRATIONS_STATE_PATH.write_text(json.dumps(estado, indent=2, ensure_ascii=False), encoding="utf-8")
    return atual

def _profile_logged(path: pathlib.Path) -> bool:
    """True once Chrome has actually written session data for this profile.

    A profile that never finished starting up only has the Crashpad stub
    directory (no Preferences) — that must not count as logged in,
    or /auth/status lies about Canva being connected when the window never
    really opened.
    """
    if not path.exists():
        return False
    # Check for Preferences in Default profile (standard) or any profile subdirectory
    for profile_dir in path.iterdir():
        if profile_dir.is_dir() and profile_dir.name != "Crashpad":
            if (profile_dir / "Preferences").exists():
                return True
    return False

async def _verificar_notion_token() -> bool:
    token = os.getenv("NOTION_TOKEN")
    if not token:
        return False
    try:
        import httpx
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                "https://api.notion.com/v1/users/me",
                headers={"Authorization": f"Bearer {token}", "Notion-Version": os.getenv("NOTION_API_VERSION", "2022-06-28")},
            )
            return r.status_code == 200
    except Exception:
        return False

@app.get("/auth/status")
async def auth_status():
    estado = _carregar_estado_integracoes()
    resultado: Dict[str, Any] = {"llm_url": os.getenv("LLM_BASE_URL", "http://127.0.0.1:8082/v1")}

    for servico, rel_dir in [("midjourney", "browser_profiles/midjourney"), ("kittl", "browser_profiles/kittl"), ("canva", "browser_profiles/canva")]:
        info = estado.get(servico, {})
        if info.get("modo") == "perfil_principal":
            # We never inspect the user's real default Chrome profile (that
            # would mean reading their personal cookies/history) — this mode
            # is trusted on the user's own confirmation from when they chose it.
            logado = True
        else:
            logado = _profile_logged(pathlib.Path(rel_dir))
            if logado:
                info = _atualizar_estado_servico(servico, logado=True, verificado_em=datetime.now().isoformat(), modo="perfil_isolado")
        resultado[f"{servico}_logged"] = logado
        resultado[f"{servico}_verificado_em"] = info.get("verificado_em")
        resultado[f"{servico}_modo"] = info.get("modo", "perfil_isolado")

    notion_ok = await _verificar_notion_token()
    info_n = estado.get("notion", {})
    if notion_ok:
        info_n = _atualizar_estado_servico("notion", configurado=True, verificado_em=datetime.now().isoformat())
    resultado["notion_configured"] = notion_ok
    resultado["notion_verificado_em"] = info_n.get("verificado_em")

    return resultado

def _clear_stale_singleton_locks(profile_dir: pathlib.Path):
    """Remove leftover Chrome Singleton* locks from a profile that was killed
    mid-startup, so the next launch isn't silently refused. Never touches
    cookies, Default/Preferences, or Local State — those are the actual
    session data and must survive every relaunch."""
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        f = profile_dir / name
        try:
            if f.exists() or f.is_symlink():
                f.unlink()
        except OSError:
            pass

@app.post("/auth/login/{service}")
async def auth_login(service: str, usar_perfil_principal: bool = False):
    urls = {
        "midjourney": ("browser_profiles/midjourney", "https://www.midjourney.com/imagine"),
        "kittl": ("browser_profiles/kittl", "https://www.kittl.com"),
        "canva": ("browser_profiles/canva", "https://www.canva.com"),
    }
    if service not in urls:
        raise HTTPException(status_code=400, detail="Serviço inválido")
    rel_dir, target_url = urls[service]

    browsers = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ]
    exe = next((b for b in browsers if pathlib.Path(b).exists()), None)
    if not exe:
        raise HTTPException(status_code=500, detail="Navegador não encontrado")

    popen_kwargs: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        # start_new_session is POSIX-only (a no-op on Windows): without a real
        # Windows detachment flag, this Chrome process stays a child of the
        # uvicorn worker, so a --reload restart (or stopping the server)
        # kills the browser mid-login — which is exactly what was breaking
        # Canva's longer OAuth flow.
        popen_kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    if usar_perfil_principal:
        # The user's everyday Chrome profile — already logged in everywhere.
        # No --user-data-dir override (Chrome falls back to its own OS
        # default profile) and no lock cleanup: that profile is not ours to
        # touch. If the user's regular Chrome is already running, Windows
        # hands this URL off to that existing window and this process exits
        # almost immediately — that is success, not a crash, so the
        # post-launch crash check below is skipped entirely for this path.
        args = [exe, "--no-first-run", "--no-default-browser-check", target_url]
        subprocess.Popen(args, **popen_kwargs)
        _atualizar_estado_servico(service, modo="perfil_principal", logado=True, verificado_em=datetime.now().isoformat())
        return {"status": "aberto", "servico": service, "perfil": "perfil_principal_do_chrome", "url": target_url}

    profile_dir = pathlib.Path(rel_dir).resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    # Canva's OAuth redirect is the slowest of the three logins, so its
    # profile is the one most often caught mid-startup by a dev-server
    # reload — that leaves a stale Singleton lock that makes Chrome silently
    # refuse to open a fresh window for it next time.
    _clear_stale_singleton_locks(profile_dir)

    args = [
        exe,
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        target_url,
    ]
    proc = subprocess.Popen(args, **popen_kwargs)
    await asyncio.sleep(0.5)
    if proc.poll() is not None and proc.returncode != 0:
        raise HTTPException(
            status_code=500,
            detail=f"Navegador encerrou imediatamente (code {proc.returncode}). Outra instância pode estar bloqueando o perfil em {profile_dir}.",
        )

    _atualizar_estado_servico(service, modo="perfil_isolado", logado=_profile_logged(profile_dir), verificado_em=datetime.now().isoformat())
    return {"status": "aberto", "servico": service, "perfil": str(profile_dir), "url": target_url}

# ============================================================================
# TAB 01 - CURADORIA & LOCUS — 1001 ESTÉTICAS
# ============================================================================

@app.post("/curadoria")
async def curadoria(req: CuradoriaRequest, background_tasks: BackgroundTasks):
    raiz = pathlib.Path(req.pasta_raiz).expanduser().resolve()
    if not raiz.is_dir():
        raise HTTPException(status_code=422, detail=f"Pasta raiz não encontrada: {raiz}")

    pastas = sorted([d for d in raiz.iterdir() if d.is_dir() and not d.name.startswith(("_", "."))])
    if req.start_nome or req.end_nome:
        if not req.start_nome or not req.end_nome:
            raise HTTPException(status_code=422, detail="Informe as estéticas inicial e final")
        try:
            nomes = {entry["nome"] for entry in editorial.resolve_range(req.start_nome, req.end_nome)}
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        pastas = [_resolver_pasta_estetica(str(raiz), nome) for nome in sorted(nomes, key=lambda name: int(editorial.taxonomy_entry(name)["numero"]))]
    if not pastas:
        raise HTTPException(status_code=422, detail="Nenhuma subpasta de estética encontrada")

    job_id = create_job("curadoria", len(pastas))
    update_job(job_id, pasta_raiz=str(raiz), criterio=req.criterio, meta=req.meta, cores=req.cores, pastas=[p.name for p in pastas])

    background_tasks.add_task(run_curadoria_job, job_id, raiz, req.criterio, req.meta, req.cores, req.usar_vision, pastas)
    return {"job_id": job_id, "status": "iniciado", "total_pastas": len(pastas)}

def _nitidez_score(path: pathlib.Path) -> float:
    """Blur-detection heuristic (variance of a discrete Laplacian) — a cheap
    local pre-filter so a folder with hundreds of raw candidates doesn't spend
    a paid Gemini Vision call on every single one. Real anatomical-defect
    judgment happens in _analisar_imagem_gemini; this just orders candidates
    sharpest-first so the vision budget (`meta` per run) goes to the most
    promising ones."""
    try:
        import numpy as np
        from PIL import Image
        img = Image.open(path).convert("L")
        img.thumbnail((512, 512))
        arr = np.asarray(img, dtype="float64")
        lap = (-4 * arr
               + np.roll(arr, 1, axis=0) + np.roll(arr, -1, axis=0)
               + np.roll(arr, 1, axis=1) + np.roll(arr, -1, axis=1))
        return float(lap[1:-1, 1:-1].var())
    except Exception:
        return 0.0

def _ler_fcc_env_key(nome: str) -> Optional[str]:
    """Get API key from multiple sources in order of preference:
    1. Standard environment variable (loaded from .env at startup)
    2. ~/.fcc/.env (Free Claude Code managed config) with JSON array format
    3. Direct environment variable
    """
    # First check standard os.environ (loaded from .env at import time)
    # Also check GOOGLE_API_KEY as alias for GEMINI_API_KEY
    env_vars_to_check = [nome]
    if nome == "GEMINI_API_KEY":
        env_vars_to_check.append("GOOGLE_API_KEY")
    for env_var in env_vars_to_check:
        valor = os.getenv(env_var)
        if valor and valor.strip():
            return valor.strip()

    # Then check ~/.fcc/.env for the special JSON array format
    caminho = pathlib.Path.home() / ".fcc" / ".env"
    if caminho.exists():
        try:
            for linha in caminho.read_text(encoding="utf-8").splitlines():
                linha = linha.strip()
                if not any(linha.startswith(f"{n}=") for n in env_vars_to_check):
                    continue
                valor = linha.split("=", 1)[1].strip()
                try:
                    if valor.startswith('"') and valor.endswith('"'):
                        valor = valor[1:-1]
                    valor = valor.replace('\\"', '"')
                    lista = json.loads(valor)
                    return lista[0] if isinstance(lista, list) and lista else valor
                except (json.JSONDecodeError, IndexError):
                    return valor
        except Exception:
            pass
    return None

GEMINI_VISION_MODELS = [model.strip() for model in os.getenv("GEMINI_VISION_MODELS", "gemini-3.1-flash-lite,gemini-2.5-flash").split(",") if model.strip()]

# Chaves "AQ." (express mode do Vertex AI) não são aceitas no endpoint
# generativelanguage — rodam no endpoint express do Vertex com ?key= na
# URL e modelo fixo do catálogo express (sem loop de GEMINI_VISION_MODELS).
VERTEX_EXPRESS_BASE = "https://aiplatform.googleapis.com/v1/publishers/google/models"
VERTEX_EXPRESS_MODEL = "gemini-3.1-flash-lite"

async def _analisar_imagem_gemini(caminho: pathlib.Path, slots_disponiveis: List[Dict], criterio: str) -> Dict[str, Any]:
    """Real multimodal defect + slot-matching audit via a direct call to
    Google's Gemini Vision REST API (NOT the local :8082 gateway — confirmed
    that gateway strips image content before forwarding and literally replies
    "this model cannot accept image input"). Rejects anatomical/generation
    defects; otherwise picks the single best-fitting open slot."""
    key = _ler_fcc_env_key("GEMINI_API_KEY")
    if not key:
        return {"erro": "GEMINI_API_KEY não encontrada (verifique GOOGLE_API_KEY no .env)", "aprovado": False}
    try:
        import httpx
        mime = "image/jpeg"
        from PIL import Image
        import io
        with Image.open(caminho) as source:
            source = source.convert("RGB")
            source.thumbnail((1024, 1024))
            buffer = io.BytesIO()
            source.save(buffer, "JPEG", quality=85)
        dados_b64 = base64.b64encode(buffer.getvalue()).decode()
        lista_slots = "\n".join(f"{s['index']}: {s['nome_arquivo']} — {s['prompt'][:550]}" for s in slots_disponiveis)
        prompt_texto = f"""You are a quality auditor for AI-generated editorial fashion art.
Curation criterion: {criterio}

Examine this image and respond in strict JSON with fields:
- "aprovado": true/false — false if ANY defect below is present
- "defeitos": array of strings from: "maos_distorcidas", "dedos_extra_ou_fundidos", "rosto_distorcido", "marca_dagua", "texto_indesejado", "desfocada", "anatomia_impossivel", "outro"
- "slot_index": the integer index of the single best-fitting slot below, or null if none fits or aprovado is false
- "confianca": 0.0-1.0 — use at least 0.8 only for a clear visual and editorial fit
- "notas": one short sentence, in Portuguese
IMG-INTRO requires the aesthetic name diegetically rendered. IMG-HERO is iconic. IMG-FORM shows structure. IMG-ANATOMY shows tactile construction. IMG-ARCHETYPE embodies its named archetype. IMG-SENSORY makes material sensation bodily present. IMG-FUNCTION shows lived social function. IMG-FRAME explores boundaries. IMG-FINAL has one full-body figure walking left-to-right from heritage toward future. Reject vague or merely decorative matches.

Available slots (index: name):
{lista_slots}"""
        payload = {
            # Vertex (inclusive express mode) exige "role" em cada Content;
            # generativelanguage tolera a ausência, então é seguro nos dois.
            "contents": [{"role": "user", "parts": [
                {"text": prompt_texto},
                {"inline_data": {"mime_type": mime, "data": dados_b64}},
            ]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
        }
        headers = {"Content-Type": "application/json"}
        if key.startswith("AQ."):
            # Chaves "AQ." (express mode do Vertex AI) rodam no endpoint express
            # do Vertex, autenticando pelo parâmetro ?key= da URL — no endpoint
            # generativelanguage elas são rejeitadas como credencial inválida.
            # Mesmo roteamento já aplicado em curation_providers.py. Modelo
            # fixo do catálogo express, sem loop de fallback de modelos.
            modelos_alvo = [VERTEX_EXPRESS_MODEL]
            url_base = VERTEX_EXPRESS_BASE
            sufixo_url = f"?key={key}"
        else:
            modelos_alvo = GEMINI_VISION_MODELS
            url_base = "https://generativelanguage.googleapis.com/v1beta/models"
            sufixo_url = ""
            headers["x-goog-api-key"] = key
        async with httpx.AsyncClient(timeout=60.0) as client:
            ultimo_erro = None
            for modelo in modelos_alvo:
                try:
                    resp = await client.post(
                        f"{url_base}/{modelo}:generateContent{sufixo_url}",
                        json=payload,
                        headers=headers,
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        texto = data["candidates"][0]["content"]["parts"][0]["text"]
                        resultado = json.loads(texto)
                        resultado["modelo_usado"] = modelo
                        return resultado
                    # Don't retry other models on auth/permission errors (401, 403)
                    if resp.status_code in (401, 403):
                        if key.startswith("AQ."):
                            return {"erro": f"{modelo}: HTTP {resp.status_code} - Chave express (AQ.) rejeitada no Vertex AI Express; gere uma nova chave express no console do Vertex AI", "aprovado": False}
                        return {"erro": f"{modelo}: HTTP {resp.status_code} - Sem permissão para usar a API Gemini (ative a Generative Language API no Google Cloud Console)", "aprovado": False}
                    ultimo_erro = f"{modelo}: HTTP {resp.status_code} {resp.text[:200]}"
                except Exception as e:
                    ultimo_erro = f"{modelo}: {e}"
            return {"erro": ultimo_erro, "aprovado": False}
    except Exception as e:
        return {"erro": str(e), "aprovado": False}

async def run_curadoria_job(job_id: str, raiz: pathlib.Path, criterio: str, meta: int, cores: Optional[str], usar_vision: bool, pastas: list):
    from curadoria_editorial import curate_aesthetic
    relatorio = []
    for i, pasta in enumerate(pastas):
        try:
            relatorio.append(await curate_aesthetic(str(raiz), pasta.name, criterio, meta, usar_vision, _analisar_imagem_gemini))
        except Exception as exc:
            relatorio.append({'estetica': pasta.name, 'erro': str(exc)})
        update_job(job_id, progresso=i + 1, concluida=pasta.name)
    pathlib.Path('curadoria_manifest.json').write_text(json.dumps(relatorio, indent=2, ensure_ascii=False), encoding='utf-8')
    update_job(job_id, status='concluido', resultado={'pastas_processadas': len(pastas), 'arquivo': 'curadoria_manifest.json', 'relatorio': relatorio})

@app.post("/gerar-fila-higgsfield")
async def gerar_fila_higgsfield(req: HiggsfieldQueueRequest):
    raiz = pathlib.Path(req.pasta_raiz).expanduser().resolve()
    if not raiz.is_dir():
        raise HTTPException(status_code=422, detail=f"Pasta não encontrada: {raiz}")

    if req.estetica:
        pastas = [_resolver_pasta_estetica(req.pasta_raiz, req.estetica)]
    elif req.start_nome and req.end_nome:
        try:
            entries = editorial.resolve_range(req.start_nome, req.end_nome)
            pastas = [_resolver_pasta_estetica(req.pasta_raiz, entry["nome"]) for entry in entries]
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    else:
        raise HTTPException(status_code=422, detail="Selecione uma estética ou uma faixa explícita")
    fila, manifest = [], []

    for d in pastas:
        destino, slots = editorial.curated_inventory(d, d.name)
        destino.mkdir(parents=True, exist_ok=True)
        for slot in slots:
            if slot["preenchido"] or slot["conflitos"]:
                continue
            fila.append(slot["prompt"])
            manifest.append({"pasta": str(destino), "estetica": editorial.taxonomy_entry(d.name)["nome"], "index": slot["index"], "slot": slot["slot_name"], "nome_arquivo": slot["nome_seo"]})

    pathlib.Path("higgsfield_queue.txt").write_text("\n".join(fila), encoding="utf-8")
    pathlib.Path("higgsfield_manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

    return {"total_prompts": len(fila), "arquivo": "higgsfield_queue.txt", "prompts": fila, "manifest": manifest, "pastas_processadas": len(pastas)}

@app.post("/importar-higgsfield")
async def importar_higgsfield():
    mf = pathlib.Path("higgsfield_manifest.json")
    if not mf.exists():
        raise HTTPException(status_code=404, detail="Gere a fila primeiro.")
    manifest = json.loads(mf.read_text(encoding="utf-8"))
    downloads = pathlib.Path.home() / "Downloads"
    novos = sorted(
        [f for f in downloads.iterdir() if f.name.startswith("hf_") and f.suffix.lower() in IMG_EXTS],
        key=lambda x: x.stat().st_mtime
    )
    movidos = 0
    for img, item in zip(novos, manifest):
        dest = pathlib.Path(item["pasta"]) / f"{item['nome_arquivo']}{img.suffix.lower()}"
        shutil.move(str(img), str(dest))
        movidos += 1
    return {"status": "concluido", "movidos": movidos}

# ============================================================================
# TAB 01 (cont.) - VISUAL REVIEW, MANUAL SWAP, APPROVAL & NOTION PUBLISH
# ============================================================================

@app.get("/pasta/{estetica}/slots")
async def listar_slots(estetica: str, pasta_raiz: str = r"D:\IDsetters\LIVRO 1 - MODA EXTRAORDINÁRIA\1001 ESTÉTICAS", cores: Optional[str] = None):
    """Full 0..(8+N) slot grid for one aesthetic: which slots are filled
    (with the actual filename, for thumbnail display), which are missing
    (with their ready-to-use prompt), and whether the folder is approved."""
    pasta = editorial.final_folder(_resolver_pasta_estetica(pasta_raiz, estetica), estetica)
    _, grade = editorial.curated_inventory(pasta.parent, estetica)
    aprovado_path = pasta / "_aprovado.json"
    return {"estetica": editorial.taxonomy_entry(estetica)["nome"], "pasta": str(pasta), "slots": grade, "aprovado": aprovado_path.exists(), "aprovado_em": json.loads(aprovado_path.read_text(encoding="utf-8"))["aprovado_em"] if aprovado_path.exists() else None}

@app.get("/pasta/{estetica}/imagem/{nome_arquivo}")
async def servir_imagem(estetica: str, nome_arquivo: str, pasta_raiz: str = r"D:\IDsetters\LIVRO 1 - MODA EXTRAORDINÁRIA\1001 ESTÉTICAS"):
    """Serves one image for thumbnails in the review grid. pathlib.Path on a
    name containing "..\\" or "/" normalizes those segments rather than
    escaping the folder, but matching against `pasta.iterdir()` (never
    trusting the client-supplied name as a path) closes that off regardless."""
    pasta = editorial.final_folder(_resolver_pasta_estetica(pasta_raiz, estetica), estetica)

    def _localizar() -> Optional[pathlib.Path]:
        return next((f for f in pasta.iterdir() if f.is_file() and f.name == nome_arquivo), None)

    # The grid can request dozens of thumbnails at once; running the directory
    # scan on a worker thread instead of inline in the event loop lets those
    # requests actually run concurrently instead of serializing behind each
    # other, which is what made the grid feel "stuck" on folders with many images.
    alvo = await asyncio.to_thread(_localizar)
    if not alvo:
        raise HTTPException(status_code=404, detail="Imagem não encontrada")
    # Trocar/remover uma imagem do slot grava o arquivo novo com o MESMO nome
    # canônico do antigo (por design) — sem isto, o navegador reconhece a
    # mesma URL já carregada antes e mostra a miniatura antiga do cache em vez
    # de buscar o arquivo atual no disco, dando a impressão de que a troca "não
    # funcionou" e a imagem apagada "sempre volta".
    return FileResponse(alvo, headers={"Cache-Control": "no-store, must-revalidate"})

@app.post("/pasta/{estetica}/trocar-slot")
async def trocar_slot(
    estetica: str,
    pasta_raiz: str = Form(r"D:\IDsetters\LIVRO 1 - MODA EXTRAORDINÁRIA\1001 ESTÉTICAS"),
    index: int = Form(...),
    arquivo: UploadFile = File(...),
):
    pasta = editorial.final_folder(_resolver_pasta_estetica(pasta_raiz, estetica), estetica)
    pasta.mkdir(parents=True, exist_ok=True)
    slots = _construir_slots(estetica, None)
    slot = next((s for s in slots if s["index"] == index), None)
    if not slot:
        # Extra legacy slots (IMG-FASHION/BEAUTY/INTERIOR SPACES) aren't in
        # build_slots(); resolve them from the live inventory so the swap
        # button works on those cards too.
        _, inventory = editorial.curated_inventory(pasta.parent, estetica)
        slot = next((s for s in inventory if s["index"] == index), None)
    if not slot:
        raise HTTPException(status_code=422, detail=f"Índice de slot inválido: {index}")
    ext = pathlib.Path(arquivo.filename or "").suffix.lower() or ".png"
    if ext not in IMG_EXTS:
        raise HTTPException(status_code=422, detail=f"Extensão não suportada: {ext}")

    # Archive whatever currently occupies the slot instead of overwriting it —
    # a swap should be reversible, not destructive. Use the slot matcher so
    # legacy sequential names (029AFGHAN 2 IMG-HERO 1) are archived too.
    existentes = editorial.find_slot_files(pasta, slot)
    if existentes:
        arquivado_dir = pasta / "_substituidas"
        arquivado_dir.mkdir(exist_ok=True)
        for f in existentes:
            destino_arquivado = arquivado_dir / f.name
            if destino_arquivado.exists():
                destino_arquivado = arquivado_dir / f"{f.stem}_{int(time.time())}{f.suffix}"
            shutil.move(str(f), str(destino_arquivado))

    destino = pasta / f"{slot['nome_seo']}{ext}"
    destino.write_bytes(await arquivo.read())
    return {"status": "trocado", "slot": slot["slot_name"], "arquivo": destino.name}


def _slot_target_name(pasta: pathlib.Path, slot: Dict[str, Any], ext: str, reservados: set) -> str:
    """Primeiro nome canônico livre para este slot: nome_seo puro, depois
    " - 2", " - 3"... — mesmo padrão de sufixo de variante usado em todo o
    resto do pipeline (organizar-final, variantes múltiplas no mesmo slot)."""
    base = slot["nome_seo"]
    candidato = f"{base}{ext}"
    n = 2
    while candidato in reservados or (pasta / candidato).exists():
        candidato = f"{base} - {n}{ext}"
        n += 1
    return candidato


class MoverSlotRequest(BaseModel):
    pasta_raiz: str = Field(default_factory=_default_pasta_raiz)
    arquivo: str
    origem_index: float
    destino_index: float


@app.post("/pasta/{estetica}/mover-slot")
async def mover_slot(estetica: str, req: MoverSlotRequest):
    """Drag-and-drop na grade de revisão: move UM arquivo existente do slot
    de origem para o slot de destino, renomeando-o para o nome canônico do
    slot de destino — e some do slot de origem (que fica com uma variante a
    menos, ou vazio, se era a única).

    Isto é o que garante que a imagem "vá para o lugar certo" no WebP/Notion
    depois: todo o resto do pipeline (find_slot_files, aprovar-e-converter,
    publicação no Notion) casa arquivo↔slot pelo NOME, nunca pela posição na
    tela — então a única forma de a posição do grid valer de verdade é
    regravar o nome do arquivo para o canônico no momento do drop, não
    apenas mover o card na interface.

    Se o destino já tem imagem(ns) mas ainda tem espaço (< MAX_IMAGES_PER_SLOT),
    a imagem arrastada simplesmente entra como mais uma variante — ninguém é
    deslocado. Um "swap" automático que empurrava o ocupante do destino de
    volta pro slot de origem foi removido por ser surpreendente e exatamente
    o que o usuário relatou como "duplicação": arrastar HERO pra cima de
    ANATOMY (já ocupado) fazia a foto de ANATOMY aparecer dentro do card de
    HERO como se tivesse sido duplicada, quando na origem era só pra ter
    adicionado uma variante nova em ANATOMY. Só quando o destino já está no
    limite de MAX_IMAGES_PER_SLOT é preciso abrir espaço — nesse caso o
    ocupante mais antigo é arquivado em _substituidas, nunca reposicionado
    para outro slot (mesma convenção de trocar-slot/remover-imagem: nunca
    destruir, nunca teletransportar para onde o usuário não pediu)."""
    if req.origem_index == req.destino_index:
        raise HTTPException(status_code=422, detail="Slot de origem e destino são o mesmo")
    pasta = editorial.final_folder(_resolver_pasta_estetica(req.pasta_raiz, estetica), estetica)
    if not pasta.is_dir():
        raise HTTPException(status_code=404, detail="Pasta FINAL não encontrada")

    def _localizar(nome: str) -> Optional[pathlib.Path]:
        return next((f for f in pasta.iterdir() if f.is_file() and f.name == nome), None)

    origem_path = await asyncio.to_thread(_localizar, req.arquivo)
    if not origem_path:
        raise HTTPException(status_code=404, detail=f"Imagem não encontrada: {req.arquivo}")

    _, inventory = editorial.curated_inventory(pasta.parent, estetica)
    origem_slot = next((s for s in inventory if s["index"] == req.origem_index), None)
    destino_slot = next((s for s in inventory if s["index"] == req.destino_index), None)
    if not origem_slot or not destino_slot:
        raise HTTPException(status_code=422, detail="Índice de slot inválido (origem ou destino)")

    destino_ocupantes = editorial.find_slot_files(pasta, destino_slot)
    arquivar_ocupante = destino_ocupantes[0] if len(destino_ocupantes) >= editorial.MAX_IMAGES_PER_SLOT else None

    def _mover() -> Dict[str, Any]:
        tmp = pasta / f"__mover_tmp_{int(time.time() * 1000)}{origem_path.suffix}"
        origem_path.rename(tmp)
        arquivado_como = None
        if arquivar_ocupante is not None:
            arquivado_dir = pasta / "_substituidas"
            arquivado_dir.mkdir(exist_ok=True)
            destino_arquivo = arquivado_dir / arquivar_ocupante.name
            if destino_arquivo.exists():
                destino_arquivo = arquivado_dir / f"{arquivar_ocupante.stem}_{int(time.time())}{arquivar_ocupante.suffix}"
            arquivar_ocupante.rename(destino_arquivo)
            arquivado_como = destino_arquivo.name
        novo_nome_origem = _slot_target_name(pasta, destino_slot, origem_path.suffix.lower(), reservados=set())
        tmp.rename(pasta / novo_nome_origem)
        return {"novo_nome": novo_nome_origem, "arquivado_como": arquivado_como}

    resultado = await asyncio.to_thread(_mover)
    return {
        "status": "movido",
        "origem_slot": origem_slot["slot_name"],
        "destino_slot": destino_slot["slot_name"],
        "arquivo_novo_nome": resultado["novo_nome"],
        "ocupante_arquivado": resultado["arquivado_como"],
    }


class RemoverImagemRequest(BaseModel):
    pasta_raiz: str = Field(default_factory=_default_pasta_raiz)
    nome_arquivo: str


@app.post("/pasta/{estetica}/imagem/remover")
async def remover_imagem(estetica: str, req: RemoverImagemRequest):
    """Remove one specific image from the review grid — the "X" on a single
    thumbnail, not the whole slot. Archives to _substituidas like every other
    cleanup in this file (trocar-slot, limpar-duplicatas): never destroy an
    original, a wrong call must stay reversible. Matches by exact filename
    against the real directory listing (never trusts the client string as a
    path), same as servir_imagem."""
    pasta = editorial.final_folder(_resolver_pasta_estetica(req.pasta_raiz, estetica), estetica)

    def _localizar() -> Optional[pathlib.Path]:
        return next((f for f in pasta.iterdir() if f.is_file() and f.name == req.nome_arquivo), None) if pasta.is_dir() else None

    alvo = await asyncio.to_thread(_localizar)
    if not alvo:
        raise HTTPException(status_code=404, detail=f"Imagem não encontrada: {req.nome_arquivo}")

    def _arquivar() -> str:
        arquivado_dir = pasta / "_substituidas"
        arquivado_dir.mkdir(exist_ok=True)
        destino = arquivado_dir / alvo.name
        if destino.exists():
            destino = arquivado_dir / f"{alvo.stem}_{int(time.time())}{alvo.suffix}"
        shutil.move(str(alvo), str(destino))
        return destino.name

    arquivado_como = await asyncio.to_thread(_arquivar)
    return {"status": "removido", "arquivo": req.nome_arquivo, "arquivado_em": arquivado_como}


def _aprovar_pasta(pasta: pathlib.Path, estetica: str, *, exigir_completo: bool) -> Dict[str, Any]:
    """Shared approval logic. Conflict (more images than MAX_IMAGES_PER_SLOT)
    always blocks — the system genuinely cannot guess which variant to keep.
    A missing slot only blocks when exigir_completo=True (the legacy strict
    endpoint); the combined "Aprovar e Converter" button approves whatever is
    curated right now and reports empty slots as a warning instead, since
    waiting for every one of 900+ aesthetics' slots to be hand-filled before
    any of them can be approved isn't the workflow — missing-slot generation
    is a separate step."""
    _, slots = editorial.curated_inventory(pasta.parent, estetica)
    faltando = [s["slot_name"] for s in slots if not s["preenchido"] and not s["conflitos"]]
    em_conflito = [s["slot_name"] for s in slots if s["conflitos"]]
    if em_conflito or (exigir_completo and faltando):
        detalhe = {
            "mensagem": f"A pasta precisa ter todos os slots preenchidos (1 a {editorial.MAX_IMAGES_PER_SLOT} imagens por slot) e nenhum conflito antes da aprovação"
            if exigir_completo
            else f"Resolva os slots em conflito (mais de {editorial.MAX_IMAGES_PER_SLOT} imagens) antes da aprovação",
            "slots_faltando": faltando,
            "slots_em_conflito": em_conflito,
        }
        raise HTTPException(status_code=409, detail=detalhe)
    preenchidos = [s["index"] for s in slots]
    (pasta / "_aprovado.json").write_text(json.dumps({
        "aprovado_em": datetime.now().isoformat(),
        "slots_preenchidos": preenchidos,
        "slots_total": len(slots),
        "slots_vazios": faltando,
        "imagens_total": sum(len(s.get("arquivos") or []) for s in slots),
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    return {
        "status": "aprovado",
        "pasta": str(pasta),
        "slots_preenchidos": len(preenchidos),
        "slots_total": len(slots),
        "slots_vazios": faltando,
        "slots": slots,
    }


@app.post("/pasta/{estetica}/aprovar")
async def aprovar_pasta(estetica: str, req: PastaEsteticaRequest):
    """Fast, atomic approval: only validates the slots already present in
    _FINAL (curated_inventory is a plain directory listing, no vision/AI
    reprocessing) and writes the approval marker. Any missing or conflicting
    slot is reported by name so the UI can show exactly what to fix, instead
    of a generic timeout-shaped failure."""
    pasta = editorial.final_folder(_resolver_pasta_estetica(req.pasta_raiz, estetica), estetica)
    return _aprovar_pasta(pasta, estetica, exigir_completo=True)


@app.post("/pasta/{estetica}/aprovar-e-converter")
async def aprovar_e_converter_estetica(estetica: str, req: PastaEsteticaRequest):
    """One click: approve the folder as currently curated (empty slots are
    reported, not blocked — only real conflicts are) and immediately convert
    every filled slot to SEO WebP. Replaces the "Aprovar Pasta" + "Converter
    para WebP" two-step flow in the review grid."""
    pasta_estetica = _resolver_pasta_estetica(req.pasta_raiz, estetica)
    pasta = editorial.final_folder(pasta_estetica, estetica)
    aprovacao = _aprovar_pasta(pasta, estetica, exigir_completo=False)
    conversao = await _converter_slots_para_webp(pasta, estetica, aprovacao.pop("slots"))
    return {**aprovacao, **conversao}


def _dedupe_pasta_completa(pasta: pathlib.Path) -> List[Dict[str, Any]]:
    """Content-hash dedup across EVERY image sitting directly in the FINAL
    folder, regardless of filename.

    The per-slot dedup below (find_duplicate_slot_files) only ever looks at
    files whose name already matches a known slot pattern (slot_pattern /
    the legacy kebab pattern). Raw, not-yet-canonical downloads dropped
    straight into _FINAL (e.g. Midjourney/Higgsfield export names like
    "afrofuturism-aesthetic-create-an-excepti (3).png" or "hf_2026...png")
    never match any slot pattern, so they were invisible to that pass: byte-
    identical copies among them were silently kept, which is why "Organizar
    e Higienizar _FINAL" could report a handful of duplicates archived while
    dozens of untouched raw duplicates remained in the folder. This pass
    catches those too, by hashing every image file in the folder regardless
    of name, before the slot-aware pass runs.

    A second, perceptual-hash pass runs afterwards for the one case exact
    hashing can never catch: the SAME picture saved twice in different
    encodings — e.g. a raw .webp download next to an earlier run's .png
    copy of the identical shot, confirmed live in production where this
    even crossed slots (the same photo auto-classified once into IMG-INTRO
    as .png and again into IMG-HERO as .webp). Byte hashes differ
    completely between formats, so only decoding to pixels catches it.
    """
    if not pasta.is_dir():
        return []
    arquivos = sorted(
        (f for f in pasta.iterdir() if f.is_file() and f.suffix.lower() in editorial.IMG_EXTS),
        key=lambda f: f.name.lower(),
    )
    vistos: Dict[str, pathlib.Path] = {}
    arquivado_dir = pasta / "_substituidas"
    arquivados: List[Dict[str, Any]] = []
    sobreviventes: List[pathlib.Path] = []
    for arquivo in arquivos:
        digest = editorial._file_hash(arquivo)
        if digest is None:
            sobreviventes.append(arquivo)
            continue
        original = vistos.get(digest)
        if original is None:
            vistos[digest] = arquivo
            sobreviventes.append(arquivo)
            continue
        arquivado_dir.mkdir(exist_ok=True)
        destino = arquivado_dir / arquivo.name
        if destino.exists():
            destino = arquivado_dir / f"{arquivo.stem}_{int(time.time())}{arquivo.suffix}"
        shutil.move(str(arquivo), str(destino))
        arquivados.append({"slot": "(arquivo bruto)", "arquivo": arquivo.name, "arquivado_em": destino.name, "duplicata_de": original.name})

    hashes_vistos: List[tuple[str, pathlib.Path]] = []
    for arquivo in sobreviventes:
        phash = editorial._perceptual_hash(arquivo)
        if phash is None:
            continue
        original = next(
            (nome for h, nome in hashes_vistos if editorial._hamming_distance(phash, h) <= editorial.PERCEPTUAL_DUP_THRESHOLD),
            None,
        )
        if original is None:
            hashes_vistos.append((phash, arquivo))
            continue
        arquivado_dir.mkdir(exist_ok=True)
        destino = arquivado_dir / arquivo.name
        if destino.exists():
            destino = arquivado_dir / f"{arquivo.stem}_{int(time.time())}{arquivo.suffix}"
        shutil.move(str(arquivo), str(destino))
        arquivados.append({"slot": "(arquivo bruto)", "arquivo": arquivo.name, "arquivado_em": destino.name, "duplicata_de": original.name, "duplicata_visual": True})
    return arquivados


def _limpar_duplicatas_pasta(pasta_estetica: pathlib.Path, estetica: str) -> Dict[str, Any]:
    """Clean up duplicate images already created by earlier buggy runs for one
    aesthetic: byte-identical copies in _FINAL are archived to _substituidas
    (never deleted — originals are never destroyed, per project convention),
    then stale duplicate WebP files left in _webp_notion are removed (those
    are regenerable derivatives, safe to delete outright).

    Runs two passes: first a whole-folder content hash dedup that catches
    raw/not-yet-canonical filenames (_dedupe_pasta_completa), then the
    slot-aware pass for anything with a recognized slot name still left."""
    pasta = editorial.final_folder(pasta_estetica, estetica)

    arquivados = _dedupe_pasta_completa(pasta)

    _, slots = editorial.curated_inventory(pasta_estetica, estetica)
    arquivado_dir = pasta / "_substituidas"
    for slot in slots:
        duplicatas = editorial.find_duplicate_slot_files(pasta, slot)
        if not duplicatas:
            continue
        arquivado_dir.mkdir(exist_ok=True)
        for arquivo in duplicatas:
            destino = arquivado_dir / arquivo.name
            if destino.exists():
                destino = arquivado_dir / f"{arquivo.stem}_{int(time.time())}{arquivo.suffix}"
            shutil.move(str(arquivo), str(destino))
            arquivados.append({"slot": slot["slot_name"], "arquivo": arquivo.name, "arquivado_em": destino.name})

    # Recompute after archiving so the WebP cleanup pass sees the now-deduplicated slots.
    _, slots_limpos = editorial.curated_inventory(pasta_estetica, estetica)
    webp_dir = pasta / "_webp_notion"
    webp_removidos: List[str] = []
    for slot in slots_limpos:
        nome_seo = slot.get("nome_seo", editorial.seo_filename(slot))
        arquivos = editorial.find_slot_files(pasta, slot)
        alvos_validos = {
            f"{nome_seo}{' - ' + str(v) if len(arquivos) > 1 else ''}.webp"
            for v in range(1, len(arquivos) + 1)
        } if arquivos else set()
        webp_removidos.extend(_limpar_webp_obsoletos(webp_dir, nome_seo, alvos_validos))

    return {
        "estetica": estetica,
        "pasta": str(pasta),
        "duplicatas_arquivadas": arquivados,
        "webp_duplicados_removidos": webp_removidos,
    }


@app.post("/pasta/{estetica}/limpar-duplicatas")
async def limpar_duplicatas_estetica(estetica: str, req: PastaEsteticaRequest):
    pasta_estetica = _resolver_pasta_estetica(req.pasta_raiz, estetica)
    return await asyncio.to_thread(_limpar_duplicatas_pasta, pasta_estetica, estetica)


async def _organizar_pasta_final(pasta_estetica: pathlib.Path, estetica: str) -> Dict[str, Any]:
    """"Organizar e Higienizar _FINAL": the single-click safe cleanup of one
    aesthetic's hand-curated FINAL folder. Dedupes byte-identical copies
    first (reusing _limpar_duplicatas_pasta), then renames every surviving
    file to the clean canonical SEO name — "{nome_seo}.ext" for a slot with
    one image, "{nome_seo} - N.ext" (N starting at 1, oldest-numbered first)
    when a slot still holds more than one genuinely distinct variant.

    Deliberately never picks a single "winner" among real variants: which
    one to use stays a manual decision in the review grid, where up to
    MAX_IMAGES_PER_SLOT can be compared side by side — collapsing that
    choice away automatically (an earlier version of this function used
    vision scoring to keep only the best and archive the rest) took away
    the human review step the grid exists for. Never deletes anything: a
    duplicate goes to _substituidas like every other cleanup in this file."""
    limpeza = await asyncio.to_thread(_limpar_duplicatas_pasta, pasta_estetica, estetica)
    pasta = editorial.final_folder(pasta_estetica, estetica)
    _, slots = await asyncio.to_thread(editorial.curated_inventory, pasta_estetica, estetica)

    renomeados: List[Dict[str, Any]] = []
    arquivado_dir = pasta / "_substituidas"

    for slot in slots:
        arquivos = [f for f in (pasta / nome for nome in slot.get("arquivos") or []) if f.is_file()]
        total = len(arquivos)
        if not total:
            continue
        for indice, arquivo in enumerate(arquivos, start=1):
            sufixo = f" - {indice}" if total > 1 else ""
            nome_canonico = f"{slot['nome_seo']}{sufixo}{arquivo.suffix.lower()}"
            if arquivo.name == nome_canonico:
                continue
            destino = pasta / nome_canonico
            if destino.exists() and destino != arquivo:
                arquivado_dir.mkdir(exist_ok=True)
                destino_arquivado = arquivado_dir / f"{destino.stem}_{int(time.time())}{destino.suffix}"
                await asyncio.to_thread(shutil.move, str(destino), str(destino_arquivado))
            await asyncio.to_thread(arquivo.rename, destino)
            renomeados.append({"slot": slot["slot_name"], "de": arquivo.name, "para": nome_canonico})

    _, slots_finais = await asyncio.to_thread(editorial.curated_inventory, pasta_estetica, estetica)
    return {
        "estetica": estetica,
        "pasta": str(pasta),
        "duplicatas_arquivadas": limpeza["duplicatas_arquivadas"],
        "webp_duplicados_removidos": limpeza["webp_duplicados_removidos"],
        "arquivos_renomeados": renomeados,
        "slots": slots_finais,
    }


async def _classificar_arquivos_brutos(pasta_estetica: pathlib.Path, estetica: str) -> Dict[str, Any]:
    """Organiza arquivos "crus" (nome não-canônico, invisível para o resto do
    pipeline) já dentro da pasta _FINAL — ex.: downloads do Midjourney/
    Higgsfield jogados direto na pasta em vez de passarem pela curadoria.

    1. Deduplica por hash PRIMEIRO (reaproveita _dedupe_pasta_completa) — nunca
       gasta uma chamada de visão em um arquivo que é cópia byte-idêntica de
       outro já presente.
    2. Classifica cada sobrevivente por visão (Gemini/Vertex Express,
       miniatura 512px/JPEG q80, concorrência limitada a 5 por vez) para
       decidir a qual slot ele pertence — nunca escolhe vencedor entre
       variantes do mesmo slot, só decide o slot certo.
    3. Respeita MAX_IMAGES_PER_SLOT: se o slot já tem 3 variantes, o arquivo
       classificado vai para _revisar (nunca apaga, nunca sobrescreve).
    4. Roda a organização canônica (dedupe + renomeação) no final, para a
       grade carregar limpa imediatamente com os novos arquivos já no nome
       certo."""
    import curation_providers

    pasta = editorial.final_folder(pasta_estetica, estetica)

    duplicatas_pre_visao = await asyncio.to_thread(_dedupe_pasta_completa, pasta)

    _, slots = await asyncio.to_thread(editorial.curated_inventory, pasta_estetica, estetica)
    reivindicados = {arquivo for slot in slots for arquivo in slot["arquivos"]}
    arquivos_brutos = sorted(
        f for f in pasta.iterdir()
        if f.is_file() and f.suffix.lower() in editorial.IMG_EXTS and f.name not in reivindicados
    )

    classificacoes: List[Dict[str, Any]] = []
    erros_classificacao: List[Dict[str, Any]] = []
    semaforo = asyncio.Semaphore(5)

    async def _classificar_um(arquivo: pathlib.Path) -> None:
        async with semaforo:
            try:
                resultado = await curation_providers.classificar_slot_arquivo_bruto(arquivo, estetica, slots)
            except Exception as exc:
                erros_classificacao.append({"arquivo": arquivo.name, "erro": str(exc)})
                return
            classificacoes.append({"arquivo": arquivo, "slot_index": resultado.get("slot_index"), "confianca": resultado.get("confianca"), "motivo": resultado.get("motivo")})

    await asyncio.gather(*(_classificar_um(arquivo) for arquivo in arquivos_brutos))

    slots_por_indice = {slot["index"]: slot for slot in slots}
    ocupacao = {slot["index"]: len(slot["arquivos"]) for slot in slots}
    revisar_dir = pasta / "_revisar"
    organizados: List[Dict[str, Any]] = []
    nao_classificados: List[str] = []

    for item in classificacoes:
        arquivo = item["arquivo"]
        slot_index = item["slot_index"]
        if slot_index is None or slot_index not in slots_por_indice:
            nao_classificados.append(arquivo.name)
            continue
        slot = slots_por_indice[slot_index]
        ocupado = ocupacao.get(slot_index, 0)
        if ocupado >= editorial.MAX_IMAGES_PER_SLOT:
            revisar_dir.mkdir(exist_ok=True)
            destino = revisar_dir / arquivo.name
            if destino.exists():
                destino = revisar_dir / f"{arquivo.stem}_{int(time.time())}{arquivo.suffix}"
            await asyncio.to_thread(shutil.move, str(arquivo), str(destino))
            organizados.append({"slot": slot["slot_name"], "arquivo": arquivo.name, "acao": "slot_cheio_revisar", "destino": destino.name})
            continue
        novo_nome = f"{slot['nome_seo']} - classificado-ia-{ocupado + 1}{arquivo.suffix.lower()}"
        destino = pasta / novo_nome
        if destino.exists():
            # Reexecução sobre um lote parcialmente processado (ex.: retry dos
            # que deram erro na visão) pode gerar o mesmo nome "ocupado+1" de
            # uma rodada anterior. Path.rename do Windows falha com
            # FileExistsError nesse caso (ao contrário do POSIX, que sobrescreve
            # silenciosamente) — sem essa checagem, isso derrubava o resto do
            # loop no meio, deixando a estética parcialmente classificada.
            destino = pasta / f"{destino.stem}_{int(time.time())}{destino.suffix}"
        await asyncio.to_thread(arquivo.rename, destino)
        ocupacao[slot_index] = ocupado + 1
        organizados.append({"slot": slot["slot_name"], "arquivo": arquivo.name, "acao": "classificado", "destino": destino.name, "confianca": item.get("confianca")})

    organizacao_final = await _organizar_pasta_final(pasta_estetica, estetica)

    return {
        "estetica": estetica,
        "pasta": str(pasta),
        "duplicatas_pre_visao": duplicatas_pre_visao,
        "arquivos_brutos_encontrados": len(arquivos_brutos),
        "classificados": organizados,
        "nao_classificados": nao_classificados,
        "erros_classificacao": erros_classificacao,
        **organizacao_final,
    }


@app.post("/pasta/{estetica}/classificar-brutos")
async def classificar_brutos_estetica(estetica: str, req: PastaEsteticaRequest):
    pasta_estetica = _resolver_pasta_estetica(req.pasta_raiz, estetica)
    return await _classificar_arquivos_brutos(pasta_estetica, estetica)


@app.post("/pasta/{estetica}/organizar-final")
async def organizar_pasta_final_estetica(estetica: str, req: PastaEsteticaRequest):
    pasta_estetica = _resolver_pasta_estetica(req.pasta_raiz, estetica)
    return await _organizar_pasta_final(pasta_estetica, estetica)


class LimparDuplicatasGeralRequest(BaseModel):
    pasta_raiz: str


@app.post("/saneamento/limpar-duplicatas-geral")
async def limpar_duplicatas_geral(req: LimparDuplicatasGeralRequest):
    """Runs the duplicate cleanup across every aesthetic folder under the
    collection root in one pass — for retroactively fixing the whole 1001
    Aesthetics library instead of one folder at a time."""
    catalogo = saneamento.catalogo_por_slug()
    resultados: List[Dict[str, Any]] = []
    total_arquivadas = 0
    total_webp_removidos = 0
    for pasta in saneamento.pastas_de_estetica(req.pasta_raiz):
        nome_estetica = saneamento._nome_estetica_da_pasta(pasta, catalogo)
        if not nome_estetica:
            continue
        final_dir = editorial.final_folder(pasta, nome_estetica)
        if not final_dir.is_dir():
            continue
        try:
            resultado = await asyncio.to_thread(_limpar_duplicatas_pasta, pasta, nome_estetica)
        except Exception as erro:
            resultados.append({"estetica": nome_estetica, "erro": str(erro)})
            continue
        if resultado["duplicatas_arquivadas"] or resultado["webp_duplicados_removidos"]:
            resultados.append(resultado)
        total_arquivadas += len(resultado["duplicatas_arquivadas"])
        total_webp_removidos += len(resultado["webp_duplicados_removidos"])
    return {
        "pasta_raiz": req.pasta_raiz,
        "esteticas_com_duplicatas": len(resultados),
        "total_duplicatas_arquivadas": total_arquivadas,
        "total_webp_duplicados_removidos": total_webp_removidos,
        "detalhes": resultados,
    }


# ============================================================================
# TAB 01 - GERAR FALTANTES DE UMA ESTÉTICA ESPECÍFICA
# ============================================================================

class PastaGerarFaltantesRequest(BaseModel):
    pasta_raiz: str = Field(default_factory=_default_pasta_raiz)
    modelo: str = DEFAULT_IMAGE_MODEL
    aspect_ratio: str = DEFAULT_IMAGE_ASPECT_RATIO

    @field_validator("modelo")
    @classmethod
    def gemini_only(cls, value):
        if value not in IMAGE_MODELS:
            raise ValueError("Use um modelo Gemini de imagem atual; Imagen foi descontinuado")
        return value

    @field_validator("aspect_ratio")
    @classmethod
    def formato_valido(cls, value):
        if value not in IMAGE_ASPECT_RATIOS:
            raise ValueError(f"Formato de imagem não suportado: {value}")
        return value


@app.post("/pasta/{estetica}/gerar-faltantes")
async def gerar_faltantes_estetica(estetica: str, req: PastaGerarFaltantesRequest, background_tasks: BackgroundTasks):
    """Generate only missing FINAL slots for a single aesthetic using Gemini."""
    from gemini_image_generator import generate_missing_slots
    from gerar_lote_referencias import references_for
    
    pasta = _resolver_pasta_estetica(req.pasta_raiz, estetica)
    destino, slots = editorial.curated_inventory(pasta, estetica, create=True)
    
    conflicts = [slot for slot in slots if len(slot["conflitos"]) > 1]
    if conflicts:
        raise HTTPException(status_code=409, detail=f"Resolva conflitos de imagens antes de gerar: {', '.join(slot['slot_name'] for slot in conflicts)}")
    
    missing = [slot for slot in slots if not slot["preenchido"] and not slot["conflitos"]]
    if not missing:
        return {"status": "nada_a_fazer", "estetica": estetica, "message": "Todos os slots já estão preenchidos"}
    
    job_id = create_job(f"gerar_faltantes_{estetica}", len(missing))
    update_job(job_id, estetica=estetica, modelo=req.modelo, aspect_ratio=req.aspect_ratio, pasta_raiz=req.pasta_raiz, missing_count=len(missing))

    background_tasks.add_task(run_gerar_faltantes_job, job_id, estetica, req.pasta_raiz, req.modelo, missing, destino, req.aspect_ratio)

    return {"job_id": job_id, "status": "iniciado", "estetica": estetica, "slots_faltantes": len(missing)}


async def run_gerar_faltantes_job(job_id: str, estetica: str, pasta_raiz: str, modelo: str, missing: list, destino: pathlib.Path, aspect_ratio: str = DEFAULT_IMAGE_ASPECT_RATIO):
    from gemini_image_generator import generate_missing_slots
    from gerar_lote_referencias import references_for

    update_job(job_id, progresso=0, concluida=f"Iniciando geração de {len(missing)} slots para {estetica}")
    try:
        result = await generate_missing_slots(missing, destino, modelo, references_for(editorial.taxonomy_entry(estetica)), aspect_ratio=aspect_ratio)
        update_job(job_id, status="concluido", progresso=len(missing), resultado={"estetica": estetica, **result})
    except Exception as exc:
        update_job(job_id, status="erro", erro=str(exc))


def _converter_para_webp(origem: pathlib.Path, destino_dir: pathlib.Path, nome_seo: Optional[str] = None, variante: int = 0, total_variantes: int = 1) -> pathlib.Path:
    """Convert one curated image to an SEO-named WebP for Notion.

    The filename is the slot's editorial SEO descriptor, never the raw source
    name: "029AFGHAN 2 IMG-HERO 1.png" becomes
    "AFGHAN 1 IMG-HERO iconic avant garde fashion editorial.webp". When a slot
    holds several variants, each gets a stable " - 2"/" - 3" suffix so files
    never overwrite each other. `nome_seo=None` keeps the source stem
    (backwards-compatible for callers that just want a plain conversion).
    """
    from PIL import Image
    destino_dir.mkdir(parents=True, exist_ok=True)
    if nome_seo:
        stem = nome_seo if total_variantes <= 1 else f"{nome_seo} - {variante}"
    else:
        stem = origem.stem
    destino = destino_dir / f"{stem}.webp"
    with Image.open(origem) as image:
        image = ImageOps.exif_transpose(image)
        # Keep alpha when the source has it (title cards/posters) instead of
        # flattening everything to RGB black; otherwise convert to RGB.
        has_alpha = image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info)
        image = image.convert("RGBA" if has_alpha else "RGB")
        image.thumbnail((2400, 2400), Image.Resampling.LANCZOS)
        image.save(destino, "WEBP", quality=86, method=_webp_encode_method())
    return destino

def _extrair_notion_page_id(url: str) -> str:
    """app.notion.com/p/<32-hex-id> -> Notion's dashed UUID form."""
    bruto = url.rstrip("/").split("/")[-1].split("?")[0][-32:]
    if not re.fullmatch(r"[0-9a-fA-F]{32}", bruto):
        raise ValueError("URL de página do Notion inválida")
    return f"{bruto[0:8]}-{bruto[8:12]}-{bruto[12:16]}-{bruto[16:20]}-{bruto[20:32]}"

async def _notion_headers() -> Dict[str, str]:
    token = os.getenv("NOTION_TOKEN")
    if not token:
        raise HTTPException(status_code=500, detail="NOTION_TOKEN não configurado em .env")
    return {
        "Authorization": f"Bearer {token}",
        "Notion-Version": os.getenv("NOTION_API_VERSION", "2026-03-11"),
    }

_ANCORAS_EDITORIAIS = {
    # Each image goes AFTER the full body of the matched topic — right
    # before whatever heading or divider comes next (see _resolver_ancora_slot)
    # — never right after the topic's own heading. Inserting right after the
    # heading put the caption before the paragraph it illustrates, which read
    # terribly; this is the fix.
    #
    # These marker strings must match the editorial headings verbatim (as
    # substrings, case-insensitive) — confirmed against the real block
    # structure of a published page, not guessed. Previous wrong markers that
    # never matched any heading ("Lighting & Shadow", "Cognitive Signature",
    # "Key Differences") silently fell through to the coarser _ANTES_DA_SECAO
    # fallback below, landing images away from their intended paragraph. See
    # CURADORIA_1001.md for the canonical anchor list.
    "IMG-FORM": "Light & Shadow",
    "IMG-ANATOMY": "Composition",
    "IMG-ARCHETYPE": "Archetype",
    "IMG-SENSORY": "Embodied Resonance",
    "IMG-FUNCTION": "Identity Signaling",
    "IMG-FRAME": "Inter-Aesthetic Relations",
    # IMG-FINAL has no primary anchor here on purpose: "Future Trajectory" is
    # followed by several unrelated subsections (Community & Reinterpretation,
    # Authenticity & Cultural Significance...) before the page's real closing
    # point, so the generic "stop at the topic's own boundary" rule above
    # lands it right after Future Trajectory's own paragraph — several
    # sections too early. The _ANTES_DA_SECAO fallback below already does the
    # right thing: go straight to directly before "EVALUATION —", wherever
    # that is on the page.
    # These three live inside FUNCTION's "Domains of Expression" subsection,
    # each right after its own domain's body — not before the Substyles
    # section (that was the wrong anchor entirely, in the wrong editorial
    # section: FRAME instead of FUNCTION). Short, partial markers tolerate
    # the exact domain label varying slightly per aesthetic entry (e.g.
    # "Beauty & Grooming" vs "Beauty & Personal Care").
    "IMG-FASHION": "Fashion, Styling",
    "IMG-BEAUTY": "Beauty &",
    "IMG-INTERIOR SPACES": "Interiors &",
}

# These go directly BEFORE the matched heading — used for slots that mark
# the very end of a whole section (right before the next one starts), and as
# the fallback when an _ANCORAS_EDITORIAIS marker above isn't found on the
# page. "FORM —"/"FEEL —"/"FUNCTION —"/"FRAME —"/"EVALUATION —" are the
# encyclopedia's own standard section-label headings (e.g.
# "FRAME — ORIGIN & LINEAGE"); matching the dash avoids false hits on
# unrelated headings that merely contain the bare word (e.g. "Ideological
# Framework" contains "frame").
_ANTES_DA_SECAO = {
    "IMG-HERO": ["FORM —"],
    "IMG-FUNCTION": ["FRAME —"],
    "IMG-FINAL": ["EVALUATION —"],
    "IMG-FORM": ["COMPOSITION"],
    "IMG-ANATOMY": ["FEEL —"],
    "IMG-ARCHETYPE": ["EMBODIED", "SENSORY"],
    "IMG-SENSORY": ["WELLNESS", "FUNCTION —"],
    "IMG-FRAME": ["SUBSTYLE", "ORIGIN"],
    "IMG-FASHION": ["BEAUTY", "SUBSTYLE"],
    "IMG-BEAUTY": ["INTERIOR", "SUBSTYLE"],
    "IMG-INTERIOR SPACES": ["SUBSTYLE", "IDENTITY"],
}

# Base slot-type prefixes, longest first, so a multi-word slot_name (e.g.
# "IMG-INTERIOR SPACES") is recognized in full instead of truncated to its
# first token (slot_name.split()[0] turned it into the wrong, unmatched
# "IMG-INTERIOR" — the real cause that slot's image always landed at the
# very end of the page instead of its editorial position).
_SLOT_PREFIXES_CONHECIDOS = sorted(
    set(editorial.FIXED_SLOT_ORDER) | set(editorial.EXTRA_SLOT_ORDER) | {"IMG-SUBSTYLE"},
    key=len,
    reverse=True,
)


def _prefixo_do_slot(slot_name: str) -> str:
    for candidato in _SLOT_PREFIXES_CONHECIDOS:
        if slot_name == candidato or slot_name.startswith(candidato + " "):
            return candidato
    return slot_name.split()[0]


def _resolver_ancora_slot(
    slot: Dict[str, Any],
    prefixo: str,
    blocos_ordenados: List[Dict[str, Any]],
    bloco_textos_heading: Dict[str, str],
    substyle_anchor_ids: Dict[str, str],
    ultimo_inserido: str | None,
) -> str | None:
    """Block id after which this slot's image must be inserted (None = append).

    Anchor/marker text is matched against HEADING blocks only
    (bloco_textos_heading) — matching any block's plain text let unrelated
    body prose falsely satisfy a short anchor word (e.g. "Composition"
    matching inside "compositions", or "FORM" matching inside "Platform"),
    dragging images far from their intended section.

    Two anchor styles, tried in order:
    - _ANCORAS_EDITORIAIS: the image goes AFTER the full body of the matched
      topic — right before whichever same-or-shallower heading or divider
      block comes next, whatever its text. The boundary is found
      structurally, never by matching the next section's own text, because
      the body that follows a given topic is written freely per aesthetic
      (quoted "voice style" lines rendered as fake H3s, tables, etc.) and
      has no fixed wording to match. This is the fix for images landing
      right after a heading and before its own body — which read terribly,
      caption first.

      The boundary heading must be same-level-or-shallower than the matched
      anchor heading, never deeper — a topic like "Main Archetype" (h3) or
      "Inter-Aesthetic Relations" (h3) has its own nested subheadings
      ("Archetypal Family", "Shared Elements", "Key Differences", all h4)
      that are part of that same topic's body and must stay BEFORE the
      image, not after only the topic's opening paragraph. Stopping at the
      first heading of any depth cut the topic off at its first child
      subheading instead of its real end. A divider is still an
      unconditional stop regardless of depth.
    - _ANTES_DA_SECAO: the image goes directly BEFORE the matched heading —
      for slots marking the very end of a whole section, and as the
      fallback when the _ANCORAS_EDITORIAIS marker above isn't found.
    """
    if ultimo_inserido:
        # Multi-variant slots keep their reading order: variant N goes right
        # after the image inserted for variant N-1 (or after the last variant
        # already published on a previous run).
        return ultimo_inserido
    def _fim_do_topico(indice_ancora: int, bloco_ancora: Dict[str, Any]) -> str:
        """Last block id of the topic whose heading sits at indice_ancora —
        right before whichever same-or-shallower heading or divider comes
        next, whatever its text (see module docstring above for why: the
        body is free-form per aesthetic and has no fixed wording to match)."""
        tipo_ancora = bloco_ancora.get("type", "")
        nivel_ancora = int(tipo_ancora.rsplit("_", 1)[-1]) if tipo_ancora.startswith("heading_") else 0

        def _e_fronteira(b: Dict[str, Any]) -> bool:
            tipo = b.get("type", "")
            if tipo == "divider":
                return True
            if tipo.startswith("heading_"):
                nivel = int(tipo.rsplit("_", 1)[-1])
                return nivel <= nivel_ancora
            return False

        fronteira = next(
            (j for j in range(indice_ancora + 1, len(blocos_ordenados))
             if _e_fronteira(blocos_ordenados[j])),
            len(blocos_ordenados),
        )
        return blocos_ordenados[fronteira - 1]["id"]

    if prefixo == "IMG-SUBSTYLE":
        # substyle_anchor_ids already resolves straight to the END of this
        # substyle's own body (its last block before the next substyle's
        # paragraph or a divider, whichever comes first — computed where it
        # is built, since unlike every other slot a substyle's anchor is a
        # PARAGRAPH, not a heading, so the generic heading-boundary walk
        # below does not apply to it).
        return substyle_anchor_ids.get(slot.get("substyle") or "")
    texto_ancora = _ANCORAS_EDITORIAIS.get(prefixo)
    if texto_ancora:
        for indice, bloco in enumerate(blocos_ordenados):
            if texto_ancora.lower() not in bloco_textos_heading.get(bloco["id"], "").lower():
                continue
            return _fim_do_topico(indice, bloco)
    for marcador in _ANTES_DA_SECAO.get(prefixo, []):
        for indice, bloco in enumerate(blocos_ordenados):
            if marcador.lower() in bloco_textos_heading.get(bloco["id"], "").lower():
                if indice > 0:
                    return blocos_ordenados[indice - 1]["id"]
                return None
    return None


def _resolver_ancoras_substyle(
    substyles: List[str],
    blocos_ordenados: List[Dict[str, Any]],
    bloco_textos: Dict[str, str],
    bloco_textos_heading: Dict[str, str],
) -> Dict[str, str]:
    """Block id after which each substyle's image must be inserted.

    Confirmed against two real published pages (Alpine, Americana): a
    substyle is always its own PARAGRAPH, never its own heading — unlike
    every other slot's anchor, which IS a heading — so it needs different
    rules from _resolver_ancora_slot's _ANCORAS_EDITORIAIS branch:

    1. The match is scoped to the "Substyles" HEADING's own section only
       (ending at the next same-or-shallower heading). Matching the
       substyle's name against any block on the whole page let it be
       satisfied by unrelated earlier prose (hashtags, aliases, the
       aesthetic's own description) before the real Substyles section was
       ever reached, landing the image outside that section entirely.
    2. The body is just that one paragraph, with no headings of its own, so
       the end-of-topic boundary can't be "the next heading" the way every
       other slot's is — that walks past every sibling substyle, all the
       way to the section's own closing heading ("Phylogenetic Mapping...").
       It is the first divider OR the next substyle's own paragraph,
       whichever comes first: Alpine's page has a divider after each
       substyle; Americana's doesn't, so the next substyle's paragraph is
       what actually ends it there.
    """
    anchors: Dict[str, str] = {}
    indice_secao = next(
        (i for i, b in enumerate(blocos_ordenados) if "substyles" in bloco_textos_heading.get(b["id"], "").lower()),
        None,
    )
    if indice_secao is None or not substyles:
        return anchors
    tipo_secao = blocos_ordenados[indice_secao].get("type", "")
    nivel_secao = int(tipo_secao.rsplit("_", 1)[-1]) if tipo_secao.startswith("heading_") else 0
    fim_secao = next(
        (j for j in range(indice_secao + 1, len(blocos_ordenados))
         if blocos_ordenados[j].get("type", "").startswith("heading_")
         and int(blocos_ordenados[j]["type"].rsplit("_", 1)[-1]) <= nivel_secao),
        len(blocos_ordenados),
    )
    substyles_lower = [(s, s.lower()) for s in substyles]
    for substyle, substyle_lower in substyles_lower:
        indice_inicio = next(
            (i for i in range(indice_secao + 1, fim_secao)
             if substyle_lower in bloco_textos.get(blocos_ordenados[i]["id"], "").lower()),
            None,
        )
        if indice_inicio is None:
            continue
        outros = [sl for nome, sl in substyles_lower if nome != substyle]
        fronteira = next(
            (j for j in range(indice_inicio + 1, fim_secao)
             if blocos_ordenados[j].get("type") == "divider"
             or any(outro in bloco_textos.get(blocos_ordenados[j]["id"], "").lower() for outro in outros)),
            fim_secao,
        )
        anchors[substyle] = blocos_ordenados[fronteira - 1]["id"]
    return anchors


async def _notion_request_com_retry(client: httpx.AsyncClient, metodo: str, url: str, tentativas: int = 3, **kwargs):
    """POST/PATCH com retry para 429/5xx/timeout — lotes de publicação não podem
    morrer no meio por um pico de rate limit do Notion."""
    for tentativa in range(tentativas):
        try:
            resposta = await getattr(client, metodo)(url, **kwargs)
        except httpx.TimeoutException:
            resposta = None
        if resposta is not None and resposta.status_code not in {429, 500, 502, 503, 504}:
            return resposta
        if tentativa + 1 < tentativas:
            await asyncio.sleep(1.5 * (2 ** tentativa))
    if resposta is None:
        raise HTTPException(status_code=504, detail=f"Notion não respondeu (timeout) em {url}")
    return resposta


async def _publicar_slots_no_notion(pasta: pathlib.Path, estetica: str, slots: List[Dict], page_id: str) -> Dict[str, Any]:
    """
    Publish already-converted WebP files to Notion at their EDITORIAL positions.
    
    Each image is inserted AFTER its semantic anchor block, following the 
    1001 Aesthetics encyclopedia editorial structure:
    
    [IMG-INTRO] -- Before everything (after page title)
    [IMG-HERO] -- After Description
    [IMG-FORM] -- After Light & Shadow
    [IMG-ANATOMY] -- After Composition
    [IMG-ARCHETYPE] -- After Archetype
    [IMG-SENSORY] -- After Embodied Resonance
    [IMG-FUNCTION] -- After Identity Signaling
    [IMG-FRAME] -- After Inter-Aesthetic Relations
    [IMG-SUBSTYLE x N] -- After each substyle entry (grouped under Substyles)
    [IMG-FINAL] -- After Future Trajectory
    """
    import httpx
    import re
    from typing import Optional
    headers = await _notion_headers()
    webp_dir = pasta / "_webp_notion"
    resultados = []

    async with httpx.AsyncClient(timeout=60.0, headers=headers) as client:
        # FETCH ALL BLOCKS
        blocos_ordenados = []
        cursor = None
        while True:
            params = {"page_size": 100}
            if cursor:
                params["start_cursor"] = cursor
            blocos_resp = await client.get(f"https://api.notion.com/v1/blocks/{page_id}/children", params=params)
            if blocos_resp.status_code != 200:
                raise HTTPException(status_code=502, detail=f"Falha ao ler pagina do Notion: {blocos_resp.status_code} {blocos_resp.text[:300]}")
            pagina = blocos_resp.json()
            blocos_ordenados.extend(pagina.get("results", []))
            if not pagina.get("has_more"):
                break
            cursor = pagina.get("next_cursor")

        # Build text content map. Editorial anchors are matched against
        # HEADING blocks only (bloco_textos_heading): matching any block's
        # plain text let a body paragraph's prose falsely satisfy an anchor —
        # e.g. "Composition" matched the word "compositions" inside an
        # unrelated opening paragraph, and "Description" (which is never an
        # actual heading in these pages) matched "descriptions" buried deep
        # in the FEEL section — both dragging the image far from its real
        # section. Restricting to headings makes substring matching safe.
        bloco_textos = {}
        bloco_textos_heading = {}
        for b in blocos_ordenados:
            bid = b["id"]
            tipo = b.get("type", "")
            rich = b.get(tipo, {}).get("rich_text", []) if tipo else []
            texto = "".join(rt.get("plain_text", "") for rt in rich).strip()
            bloco_textos[bid] = texto
            if tipo.startswith("heading_"):
                bloco_textos_heading[bid] = texto

        # Deduplication: a slot published once is never uploaded twice.
        # Tracked on disk by webp FILENAME (_notion_publicado.json), never by
        # parsing the Notion caption — the caption is pure accessible
        # alt-text with no technical marker, so there would be nothing
        # reliable left to match against.
        manifesto = _carregar_manifesto_notion(webp_dir)

        # Taxonomy info
        tax = _carregar_taxonomia().get(estetica.upper())
        archetype_name = tax.get("archetype") if tax else None
        substyles = tax.get("substyles", []) if tax else []
        estetica_desc = tax.get("descricao", "") if tax else ""

        # Substyle anchors — see _resolver_ancoras_substyle for the full
        # rationale (confirmed against two real published pages, Alpine and
        # Americana): substyles are paragraphs, never headings, so they need
        # their own scoping and boundary logic instead of the heading-based
        # rules every other slot uses.
        substyle_anchor_ids = _resolver_ancoras_substyle(substyles, blocos_ordenados, bloco_textos, bloco_textos_heading)

        for s in slots:
            prefixo = _prefixo_do_slot(s["slot_name"])
            arquivos = editorial.find_slot_files(pasta, s)
            if not arquivos:
                resultados.append({"slot": s["slot_name"], "status": "sem_arquivo", "publicadas": 0})
                continue
            if len(arquivos) > editorial.MAX_IMAGES_PER_SLOT:
                resultados.append({"slot": s["slot_name"], "status": "conflito", "arquivos": [a.name for a in arquivos]})
                continue
            total_variantes = len(arquivos)
            webp_convertidos = []
            for variante, arquivo in enumerate(arquivos, start=1):
                # Nome determinístico do alvo ({nome_seo}[ - {variante}].webp):
                # se já existe de uma execução anterior, reutiliza — sem reconverter
                # e sem criar sufixos de colisão que quebrariam a deduplicação
                # da publicação em reexecuções.
                sufixo_variante = f" - {variante}" if total_variantes > 1 else ""
                alvo_esperado = webp_dir / f"{s['nome_seo']}{sufixo_variante}.webp"
                if alvo_esperado.is_file():
                    webp_convertidos.append(alvo_esperado)
                    continue
                webp_convertidos.append(await asyncio.to_thread(
                    _converter_para_webp,
                    arquivo,
                    webp_dir,
                    nome_seo=s["nome_seo"],
                    variante=variante,
                    total_variantes=total_variantes,
                ))
            # Republish-safe ordering: when some variants of this slot were
            # already published on a previous run, keep appending after the
            # last one so the page order is never scrambled. Matched by the
            # webp FILENAME (nome_seo is unique per slot), never by caption.
            ultimo_inserido = None
            maior_variante = -1
            for nome_variante, entrada in manifesto.items():
                if entrada.get("page_id") != page_id or not nome_variante.startswith(s["nome_seo"]):
                    continue
                correspondencia = re.search(r" - (\d+)\.webp$", nome_variante)
                numero_variante = int(correspondencia.group(1)) if correspondencia else 1
                if numero_variante > maior_variante:
                    maior_variante = numero_variante
                    ultimo_inserido = entrada.get("block_id") or ultimo_inserido
            # Accessible alt-text: normally already cached by "Converter para
            # WebP" (near-zero cost here); this call only ever hits Gemini for
            # an image that reaches "Publicar no Notion" without having gone
            # through that step first. IMG-INTRO has no caption (it becomes
            # the page cover), so it never needs describing.
            alt_text_map: Dict[str, str] = {}
            if prefixo != "IMG-INTRO" and webp_convertidos:
                alt_text_map = await _garantir_legendas_acessibilidade(
                    webp_dir, estetica, [(wp, s["slot_name"]) for wp in webp_convertidos]
                )
            for variante, (arquivo, webp_path) in enumerate(zip(arquivos, webp_convertidos), start=1):
                if prefixo != "IMG-INTRO":
                    entrada_existente = manifesto.get(webp_path.name) or {}
                    if entrada_existente.get("page_id") == page_id:
                        # Only truly skip when the FILE's content still matches
                        # what was published — same filename, new content (a
                        # swapped image in "Trocar Slot", or a re-run of
                        # "Organizar e Higienizar") must never be silently
                        # treated as already published, or a replacement image
                        # is accepted on disk but never reaches Notion.
                        hash_atual = await asyncio.to_thread(_hash_webp, webp_path)
                        if entrada_existente.get("hash") == hash_atual:
                            resultados.append({"slot": s["slot_name"], "arquivo": webp_path.name, "status": "ja_publicado"})
                            continue
                alt_text = alt_text_map.get(str(webp_path), "")
                # Pure accessible alt-text, nothing else. A "[SLOT] filename"
                # technical prefix here was a real editorial bug — it leaked
                # developer bookkeeping into the caption readers actually
                # see, and pushed the real description out of view. The SEO
                # filename already carries that information on disk; when
                # alt-text generation failed, fall back to the slot's own
                # human-readable SEO description instead of the filename.
                legenda = alt_text or editorial.SEO_DESCRIPTIONS.get(prefixo, "")
                # IMG-INTRO always sets the cover, even when the page already
                # has one (a stale manual banner must never block the curated
                # slot 0 image from becoming the featured cover). Re-running
                # the publisher is safe: the capa PATCH is idempotent.
                destino_ancora = _resolver_ancora_slot(
                    s, prefixo, blocos_ordenados, bloco_textos_heading, substyle_anchor_ids, ultimo_inserido,
                )
                create_resp = await _notion_request_com_retry(
                    client,
                    "post",
                    "https://api.notion.com/v1/file_uploads",
                    json={"mode": "single_part", "filename": webp_path.name, "content_type": "image/webp"},
                )
                if create_resp.status_code != 200:
                    raise HTTPException(status_code=502, detail=f"Falha ao criar upload no Notion: {create_resp.status_code} {create_resp.text[:300]}")
                upload_id = (create_resp.json() or {}).get("id")
                if not upload_id:
                    raise HTTPException(status_code=502, detail=f"Notion nao retornou id de upload para {webp_path.name}")
                image_bytes = await asyncio.to_thread(webp_path.read_bytes)
                send_resp = await _notion_request_com_retry(
                    client,
                    "post",
                    f"https://api.notion.com/v1/file_uploads/{upload_id}/send",
                    files={"file": (webp_path.name, image_bytes, "image/webp")},
                )
                if send_resp.status_code != 200:
                    raise HTTPException(status_code=502, detail=f"Falha ao enviar {webp_path.name} ao Notion: {send_resp.status_code} {send_resp.text[:300]}")
                status_upload = (send_resp.json() or {}).get("status")
                if status_upload and status_upload != "uploaded":
                    raise HTTPException(status_code=502, detail=f"Upload de {webp_path.name} retornou status inesperado: {status_upload}")
                if prefixo == "IMG-INTRO":
                    # IMG-INTRO is always a single, aesthetic-named file
                    # (find_slot_files already dedupes it to one canonical
                    # image). It is the page's cover property, not a body
                    # block — set it directly instead of inserting a block
                    # (which is also what "after" anchoring can never target).
                    capa_resp = await _notion_request_com_retry(
                        client,
                        "patch",
                        f"https://api.notion.com/v1/pages/{page_id}",
                        json={"cover": {"type": "file_upload", "file_upload": {"id": upload_id}}},
                    )
                    if capa_resp.status_code != 200:
                        raise HTTPException(status_code=502, detail=f"Falha ao definir capa ({webp_path.name}) no Notion: {capa_resp.status_code} {capa_resp.text[:300]}")
                    resultados.append({"slot": s["slot_name"], "arquivo": webp_path.name, "upload_id": upload_id, "status": "capa_definida"})
                    continue
                bloco_imagem = {
                    "object": "block",
                    "type": "image",
                    "image": {
                        "type": "file_upload",
                        "file_upload": {"id": upload_id},
                        "caption": [{"type": "text", "text": {"content": legenda}}] if legenda else [],
                    },
                }
                corpo = {"children": [bloco_imagem]}
                if destino_ancora:
                    # O parâmetro plano "after" foi descontinuado pela API do
                    # Notion e removido do schema a partir da versão usada aqui
                    # (ver NOTION_API_VERSION): o corpo tem additionalProperties
                    # desabilitado, então "after" solto é rejeitado com
                    # "body.after should be not present". O substituto é o
                    # objeto "position" com type "after_block".
                    corpo["position"] = {"type": "after_block", "after_block": {"id": destino_ancora}}
                patch_resp = await _notion_request_com_retry(
                    client,
                    "patch",
                    f"https://api.notion.com/v1/blocks/{page_id}/children",
                    json=corpo,
                )
                if patch_resp.status_code != 200:
                    raise HTTPException(status_code=502, detail=f"Falha ao inserir {webp_path.name} no Notion: {patch_resp.status_code} {patch_resp.text[:300]}")
                criados = (patch_resp.json() or {}).get("results") or []
                if criados and isinstance(criados[0].get("id"), str):
                    ultimo_inserido = criados[0]["id"]
                manifesto[webp_path.name] = {
                    "block_id": ultimo_inserido or "",
                    "page_id": page_id,
                    "hash": await asyncio.to_thread(_hash_webp, webp_path),
                }
                await asyncio.to_thread(_salvar_manifesto_notion, webp_dir, manifesto)
                resultados.append({
                    "slot": s["slot_name"],
                    "arquivo": webp_path.name,
                    "upload_id": upload_id,
                    "bloco_id": ultimo_inserido,
                    "status": "publicado",
                })
            checkpoint_publicacao = {
                "estetica": estetica,
                "page_id": page_id,
                "atualizado_em": datetime.now().astimezone().isoformat(),
                "slots": [r for r in resultados if r.get("slot") == s["slot_name"]],
            }
            await asyncio.to_thread(
                (webp_dir / ".publicacao_status.json").write_text,
                json.dumps(checkpoint_publicacao, ensure_ascii=False, indent=2),
                "utf-8",
            )
    return {"estetica": estetica, "page_id": page_id, "resultados": resultados}


def _limpar_webp_obsoletos(webp_dir: pathlib.Path, nome_seo: str, alvos_validos: set[str]) -> List[str]:
    """Remove stale/duplicate WebP files left in _webp_notion for one slot.

    Before saving the new conversion(s), delete any existing "<nome_seo>.webp"
    or "<nome_seo> - N.webp" in webp_dir that is not one of this run's
    expected targets — leftovers from a previous run with more (duplicate)
    variants than the current, deduplicated slot content. These are generated
    derivatives (freely regenerable), never the curated originals, so removing
    them here is safe. Returns the names removed.
    """
    if not webp_dir.is_dir():
        return []
    removidos = []
    pattern = re.compile(rf"^{re.escape(nome_seo)}(?: - \d+)?$", re.IGNORECASE)
    for existente in webp_dir.iterdir():
        if existente.is_file() and existente.suffix.lower() == ".webp" and pattern.match(existente.stem) and existente.name not in alvos_validos:
            existente.unlink()
            removidos.append(existente.name)
    return removidos


def _hash_webp(caminho: pathlib.Path) -> str:
    """Hash of the image's decoded PIXEL content, never its raw file bytes.

    _gravar_descricao_webp embeds the alt-text into the file's own EXIF by
    re-saving it — that changes the file's bytes without changing a single
    pixel. Hashing raw bytes made the cache invalidate itself the moment it
    wrote that metadata: every "Publicar no Notion" after a "Converter para
    WebP" (which reuses the existing, already-tagged file instead of
    reconverting) saw a different hash and silently re-spent a Gemini call
    describing an image it had already described seconds earlier."""
    from PIL import Image

    with Image.open(caminho) as imagem:
        imagem = ImageOps.exif_transpose(imagem)
        return hashlib.sha256(imagem.convert("RGBA").tobytes()).hexdigest()


def _carregar_cache_alt_text(webp_dir: pathlib.Path) -> Dict[str, str]:
    cache_path = webp_dir / "_alt_text_cache.json"
    if not cache_path.is_file():
        return {}
    try:
        dados = json.loads(cache_path.read_text(encoding="utf-8"))
        return dados if isinstance(dados, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _salvar_cache_alt_text(webp_dir: pathlib.Path, cache: Dict[str, str]) -> None:
    cache_path = webp_dir / "_alt_text_cache.json"
    cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


def _carregar_manifesto_notion(webp_dir: pathlib.Path) -> Dict[str, Dict[str, str]]:
    """Which webp files were already published, and where — keyed by
    filename, never by caption text (the visible caption is pure accessible
    alt-text, with no technical tag left to parse back out). Each entry also
    carries the published file's pixel hash: "already published" only
    counts when the file on disk still matches that hash — a filename is
    reused deterministically ({nome_seo}[ - N].webp) across reconversions,
    so a swapped image (via "Trocar Slot" or re-running "Organizar e
    Higienizar") keeps the same filename with different content, and must
    be republished, not silently skipped. This on-disk manifest is what
    makes "Publicar no Notion" idempotent and lets multi-variant slots keep
    appending after their own last-published variant."""
    manifest_path = webp_dir / "_notion_publicado.json"
    if not manifest_path.is_file():
        return {}
    try:
        dados = json.loads(manifest_path.read_text(encoding="utf-8"))
        return dados if isinstance(dados, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _salvar_manifesto_notion(webp_dir: pathlib.Path, manifesto: Dict[str, Dict[str, str]]) -> None:
    manifest_path = webp_dir / "_notion_publicado.json"
    manifest_path.write_text(json.dumps(manifesto, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


def _gravar_descricao_webp(caminho: pathlib.Path, texto: str) -> None:
    """Best-effort: embed the alt-text as the WebP's own EXIF ImageDescription,
    so the file carries an accessible description even outside Notion. Not
    every Pillow/libwebp build accepts EXIF on WebP save — any failure here
    is silently ignored, this is a bonus, never a requirement. Re-encodes
    with the same quality/method as the original conversion so embedding the
    description never degrades the image."""
    try:
        from PIL import Image

        with Image.open(caminho) as imagem:
            exif = imagem.getexif()
            exif[0x010E] = texto  # ImageDescription
            imagem.save(caminho, "WEBP", quality=86, method=_webp_encode_method(), exif=exif.tobytes())
    except Exception:
        pass


async def _garantir_legendas_acessibilidade(
    webp_dir: pathlib.Path,
    nome_estetica: str,
    itens: List[tuple[pathlib.Path, str]],
) -> Dict[str, str]:
    """Ensure every (webp_path, slot_name) pair has a cached, real English
    alt-text description — generating only the ones missing from the on-disk
    cache (keyed by the WebP's own content hash), so re-running "Converter
    para WebP" or "Publicar no Notion" never re-spends a Gemini call on an
    image it already described. Runs up to 5 generations concurrently so one
    aesthetic's whole slot set describes in a couple of seconds, not serially.
    Returns {str(webp_path): alt_text} for every file that exists on disk."""
    import curation_providers

    cache = _carregar_cache_alt_text(webp_dir)
    digests: Dict[str, str] = {}
    faltando: List[tuple[str, pathlib.Path, str]] = []
    for webp_path, slot_name in itens:
        if not webp_path.is_file():
            continue
        digest = await asyncio.to_thread(_hash_webp, webp_path)
        digests[str(webp_path)] = digest
        if digest not in cache:
            faltando.append((digest, webp_path, slot_name))

    if faltando:
        semaforo = asyncio.Semaphore(5)

        async def _gerar_um(digest: str, webp_path: pathlib.Path, slot_name: str) -> None:
            async with semaforo:
                try:
                    texto = await curation_providers.gerar_legenda_acessibilidade(webp_path, nome_estetica, slot_name)
                except Exception as erro:
                    print(f"[alt-text] falha ao descrever {webp_path.name}: {erro}")
                    return
                cache[digest] = texto
                await asyncio.to_thread(_gravar_descricao_webp, webp_path, texto)

        await asyncio.gather(*(_gerar_um(d, w, s) for d, w, s in faltando))
        _salvar_cache_alt_text(webp_dir, cache)

    return {caminho: cache.get(digest, "") for caminho, digest in digests.items()}


async def _converter_slots_para_webp(pasta: pathlib.Path, estetica: str, slots: List[Dict]) -> Dict[str, Any]:
    """Convert all approved slot images to WebP with SEO-optimized filenames.

    Exactly one WebP per distinct image per slot: source files are already
    deduplicated by content in find_slot_files, and any stale/duplicate WebP
    left behind by a previous run is removed before the new one is saved.
    Returns conversion results.
    """
    webp_dir = pasta / "_webp_notion"
    webp_dir.mkdir(parents=True, exist_ok=True)
    resultados = []
    convertidos: List[tuple[pathlib.Path, str]] = []

    for s in slots:
        arquivos = editorial.find_slot_files(pasta, s)
        nome_seo = s.get("nome_seo", editorial.seo_filename(s))
        if not arquivos:
            resultados.append({"slot": s["slot_name"], "status": "ausente"})
            continue
        if len(arquivos) > editorial.MAX_IMAGES_PER_SLOT:
            resultados.append({"slot": s["slot_name"], "status": "conflito", "detalhe": f"{len(arquivos)} imagens para o mesmo slot (max {editorial.MAX_IMAGES_PER_SLOT}) - resolva na revisao visual"})
            continue

        alvos_validos = {
            f"{nome_seo}{' - ' + str(v) if len(arquivos) > 1 else ''}.webp"
            for v in range(1, len(arquivos) + 1)
        }
        _limpar_webp_obsoletos(webp_dir, nome_seo, alvos_validos)

        for variante, origem in enumerate(arquivos, start=1):
            rotulo = s["slot_name"] if len(arquivos) == 1 else f"{s['slot_name']} ({variante}/{len(arquivos)})"
            try:
                webp_path = _converter_para_webp(origem, webp_dir, nome_seo=nome_seo, variante=variante, total_variantes=len(arquivos))
                resultados.append({"slot": rotulo, "arquivo_original": origem.name, "webp": str(webp_path), "status": "convertido"})
                # IMG-INTRO becomes the page cover, never a captioned image
                # block — Notion covers have no alt-text field, so describing
                # it would be a wasted vision call.
                if s["slot_name"] != "IMG-INTRO":
                    convertidos.append((webp_path, s["slot_name"]))
            except Exception as e:
                resultados.append({"slot": rotulo, "arquivo": origem.name, "status": "erro_webp", "detalhe": str(e)})

    if convertidos:
        legendas = await _garantir_legendas_acessibilidade(webp_dir, estetica, convertidos)
        for resultado in resultados:
            if resultado.get("status") == "convertido":
                resultado["alt_text"] = legendas.get(resultado["webp"], "")

    return {"estetica": estetica, "webp_dir": str(webp_dir), "resultados": resultados}

@app.post("/pasta/{estetica}/converter-webp")
async def converter_webp_estetica(estetica: str, req: PastaEsteticaRequest):
    """Convert approved images to WebP with SEO filenames. Does NOT publish to Notion."""
    pasta = editorial.final_folder(_resolver_pasta_estetica(req.pasta_raiz, estetica), estetica)
    if not (pasta / "_aprovado.json").exists():
        raise HTTPException(status_code=409, detail="Pasta ainda não aprovada — use 'Aprovar Pasta' antes de converter.")
    _, slots = editorial.curated_inventory(_resolver_pasta_estetica(req.pasta_raiz, estetica), estetica)
    return await _converter_slots_para_webp(pasta, estetica, slots)


@app.post("/pasta/{estetica}/publicar-notion")
async def publicar_notion_estetica_v2(estetica: str, req: PastaEsteticaRequest):
    """Publish already-converted WebP files to Notion. Run converter-webp first."""
    pasta = editorial.final_folder(_resolver_pasta_estetica(req.pasta_raiz, estetica), estetica)
    if not (pasta / "_aprovado.json").exists():
        raise HTTPException(status_code=409, detail="Pasta ainda não aprovada — use 'Aprovar Pasta' antes de publicar no Notion.")
    tax = _carregar_taxonomia().get(estetica.upper())
    if not tax or not tax.get("notion_url"):
        raise HTTPException(status_code=404, detail=f"Página do Notion não encontrada na taxonomia para {estetica}")
    page_id = _extrair_notion_page_id(tax["notion_url"])
    _, slots = editorial.curated_inventory(_resolver_pasta_estetica(req.pasta_raiz, estetica), estetica)
    return await _publicar_slots_no_notion(pasta, estetica, slots, page_id)


async def publicar_notion(target, *args, **kwargs):
    """Dispatch legacy collection publishing and curated aesthetic publishing."""
    if isinstance(target, str):
        return await publicar_notion_estetica_v2(target, *args, **kwargs)
    return await publicar_colecao_notion(target, *args, **kwargs)


def _job_is_active() -> bool:
    return any(
        job.get("status") in {"queued", "running"}
        for job in curation_jobs.values()
    )


def _job_thumbnails() -> list[str]:
    if not OUTPUT_DIR.is_dir():
        return []
    images = sorted(
        (
            path
            for path in OUTPUT_DIR.rglob("*")
            if path.is_file() and path.suffix.lower() in SUPPORTED_EXTENSIONS
        ),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )[:8]
    return [
        "/generated/" + path.relative_to(OUTPUT_DIR).as_posix()
        for path in images
    ]


async def _run_api_job(
    job_id: str,
    criterio: str,
    reference_url: str | None = None,
    root: Path = DEFAULT_INPUT_DIR,
    target_count: int = TARGET_COUNT,
) -> None:
    job = curation_jobs[job_id]
    job["status"] = "running"

    async def report_progress(update: dict[str, object]) -> None:
        job.update(update)
        job["thumbnails"] = _job_thumbnails()

    try:
        summary = await processar_pastas_locais(
            root=root,
            criterio=criterio,
            output_dir=OUTPUT_DIR,
            titulo=f"Curadoria {date.today().isoformat()}",
            database_id=os.environ.get("NOTION_DATABASE_ID", ""),
            parent_page_id=os.environ.get("NOTION_PARENT_PAGE_ID", ""),
            progress_callback=report_progress,
            reference_url=reference_url,
            target_count=target_count,
        )
        job.update(summary)
        job["status"] = "completed_with_errors" if int(summary["failed"]) else "completed"
    except Exception as exc:
        job["status"] = "failed"
        job["error"] = f"{type(exc).__name__}: {exc}"
        raise


async def _run_clone_job(
    job_id: str,
    variacoes: list[str],
    motor: Literal["midjourney", "kittl", "flux"],
    reference_image: Path | None,
) -> None:
    job = curation_jobs[job_id]
    job.update({"status": "running", "total": len(variacoes)})
    errors: list[dict[str, str]] = []
    generated: list[str] = []
    items = job["items"]
    assert isinstance(items, list)
    destination_dir = OUTPUT_DIR / "direcao_arte" / job_id

    for index, variacao in enumerate(variacoes, start=1):
        destination = destination_dir / f"{motor}_{index:04d}.png"
        job["current_folder"] = variacao
        item = items[index - 1]
        assert isinstance(item, dict)
        prompt = item["prompt"]
        assert isinstance(prompt, str)
        item["status"] = "running"
        try:
            if motor == "flux":
                image_path = await gerar_flux(prompt, destination)
            elif motor == "kittl":
                image_path = await gerar_kittl(prompt, destination)
            else:
                image_path = await gerar_midjourney_web(
                    prompt,
                    destination,
                    reference_image=reference_image,
                )
            thumbnail = "/generated/" + image_path.relative_to(OUTPUT_DIR).as_posix()
            generated.append(thumbnail)
            item.update({"status": "completed", "thumbnail": thumbnail})
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            errors.append({"variacao": variacao, "error": error})
            item.update({"status": "failed", "error": error})

        job.update(
            {
                "completed": index,
                "processed": len(generated),
                "failed": len(errors),
                "errors": errors,
                "thumbnails": generated[-8:],
            }
        )

    job["current_folder"] = None
    job["status"] = "completed_with_errors" if errors else "completed"


@app.post("/iniciar-curadoria", status_code=202)
async def iniciar_curadoria(
    request: CuradoriaRequest,
    background_tasks: BackgroundTasks,
) -> dict[str, object]:
    load_env()
    if not request.criterio.strip():
        raise HTTPException(status_code=422, detail="criterio must not be empty")
    if request.reference_url:
        try:
            _validate_midjourney_reference_url(request.reference_url)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    root = (
        Path(request.pasta_raiz).expanduser()
        if request.pasta_raiz
        else DEFAULT_INPUT_DIR
    )
    if request.pasta_raiz is None:
        root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir():
        raise HTTPException(status_code=422, detail=f"Folder not found: {root}")
    if _job_is_active():
        raise HTTPException(status_code=409, detail="A curation job is already active")
    DEFAULT_INPUT_DIR.mkdir(parents=True, exist_ok=True)

    job_id = uuid.uuid4().hex
    curation_jobs[job_id] = {
        "job_id": job_id,
        "status": "queued",
        "total": 0,
        "completed": 0,
        "processed": 0,
        "skipped": 0,
        "failed": 0,
        "errors": [],
        "current_folder": None,
    }
    background_tasks.add_task(
        _run_api_job,
        job_id,
        request.criterio.strip(),
        request.reference_url,
        root,
        request.meta_imagens,
    )
    return {"job_id": job_id, "status": "queued"}


@app.post("/iniciar-clonagem", status_code=202, include_in_schema=False)
async def iniciar_direcao_arte(
    request: DirecaoArteRequest,
    background_tasks: BackgroundTasks,
) -> dict[str, object]:
    if "{variavel}" not in request.prompt_template:
        raise HTTPException(
            status_code=422,
            detail="prompt_template must include the {variavel} placeholder",
        )
    variacoes = [item.strip() for item in request.variacoes]
    if any(not item for item in variacoes):
        raise HTTPException(
            status_code=422,
            detail="Variation entries must not be empty",
        )
    prompts = request.prompts
    if prompts is not None:
        if len(prompts) != len(variacoes):
            raise HTTPException(
                status_code=422,
                detail="Provide exactly one prompt for each variation",
            )
        prompts = [prompt.strip() for prompt in prompts]
        if any(not prompt for prompt in prompts):
            raise HTTPException(status_code=422, detail="Prompts must not be empty")
    if bool(request.image_path) and request.image_data is not None:
        raise HTTPException(
            status_code=422,
            detail="Provide either image_path or image_data, not both",
        )
    if (
        (request.image_path or request.image_data is not None)
        and request.motor != "midjourney"
    ):
        raise HTTPException(
            status_code=422,
            detail="Only Midjourney Web currently accepts an image reference",
        )
    if _job_is_active():
        raise HTTPException(status_code=409, detail="Another image job is already active")

    job_id = uuid.uuid4().hex
    reference_image = None
    if request.image_path:
        reference_image = Path(request.image_path).expanduser()
        if not reference_image.is_file():
            raise HTTPException(
                status_code=422,
                detail=f"Reference image not found: {reference_image}",
            )
        if reference_image.stat().st_size > 20 * 1024 * 1024:
            raise HTTPException(
                status_code=413,
                detail="Reference images must be 20 MiB or smaller",
            )
        try:
            with Image.open(reference_image) as image:
                image.verify()
        except (OSError, ValueError) as exc:
            raise HTTPException(
                status_code=422,
                detail="Invalid reference image",
            ) from exc
    elif request.image_data is not None:
        try:
            encoded = request.image_data.partition(",")[2] or request.image_data
            image_bytes = base64.b64decode(encoded, validate=True)
            if len(image_bytes) > 20 * 1024 * 1024:
                raise HTTPException(
                    status_code=413,
                    detail="Reference images must be 20 MiB or smaller",
                )
            with Image.open(io.BytesIO(image_bytes)) as image:
                image_format = image.format
                image.verify()
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="Invalid reference image") from exc
        extension = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}.get(
            image_format or ""
        )
        if extension is None:
            raise HTTPException(
                status_code=422,
                detail="Reference image must be JPEG, PNG, or WebP",
            )
        reference_image = OUTPUT_DIR / "direcao_arte" / job_id / f"reference{extension}"
        reference_image.parent.mkdir(parents=True, exist_ok=True)
        reference_image.write_bytes(image_bytes)

    curation_jobs[job_id] = {
        "job_id": job_id,
        "status": "queued",
        "total": len(variacoes),
        "completed": 0,
        "processed": 0,
        "failed": 0,
        "errors": [],
        "current_folder": None,
        "thumbnails": [],
        "items": [
            {
                "index": index,
                "variacao": variacao,
                "estetica": variacao,
                "prompt": (
                    prompts[index - 1]
                    if prompts is not None
                    else request.prompt_template.replace("{variavel}", variacao)
                ),
                "motor": request.motor,
                "status": "queued",
                "thumbnail": None,
                "error": None,
            }
            for index, variacao in enumerate(variacoes, start=1)
        ],
    }
    background_tasks.add_task(
        _run_clone_job,
        job_id,
        variacoes,
        request.motor,
        reference_image,
    )
    return {"job_id": job_id, "status": "queued"}

async def explorar_prompts_legado(
    request: ExploracaoDirecaoRequest,
) -> dict[str, list[str]]:
    try:
        prompts = await expandir_direcao_visual_midjourney(
            request.brief.strip(),
            quantidade=request.quantidade,
        )
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"prompts": prompts}

# ============================================================================
# TAB 02 - CLONAGEM EM LOTE (Batch Cloning)
# ============================================================================

@app.post("/clonar-esteticas")
async def clonar_esteticas(req: ClonagemRequest, background_tasks: BackgroundTasks):
    if not req.esteticas:
        raise HTTPException(status_code=422, detail="Lista de estéticas vazia")
    job_id = create_job("clonagem", len(req.esteticas))
    update_job(job_id, motor=req.motor, imagem_base=req.imagem_base, prompt_molde=req.prompt_molde, esteticas=req.esteticas, cores=req.cores)
    background_tasks.add_task(run_clonagem_job, job_id, req)
    return {"job_id": job_id, "status": "iniciado", "total": len(req.esteticas)}

async def run_clonagem_job(job_id: str, req: ClonagemRequest):
    for i, estetica in enumerate(req.esteticas):
        prompt = req.prompt_molde.format(estetica=estetica)
        if req.cores:
            prompt += f" --cores {req.cores}"
        await asyncio.sleep(0.2)
        update_job(job_id, progresso=i+1, concluida=estetica)
    update_job(job_id, status="concluido")

# ============================================================================
# TAB 03 - EXPLORADOR DE LOCUS / DIREÇÃO DE ARTE
# ============================================================================

@app.post("/iniciar-direcao", status_code=202)
async def iniciar_direcao(request: Request, background_tasks: BackgroundTasks):
    payload = await request.json()
    try:
        if "prompt_template" in payload:
            return await iniciar_direcao_arte(ClonagemRequest.model_validate(payload), background_tasks)
        req = DirecaoRequest.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc
    job_id = create_job("direcao", 3)
    update_job(job_id, conceito=req.conceito, cores=req.cores, usar_locus=req.usar_locus)
    background_tasks.add_task(run_direcao_job, job_id, req)
    return {"job_id": job_id, "status": "iniciado"}

async def run_direcao_job(job_id: str, req: DirecaoRequest):
    update_job(job_id, progresso=1, etapa="chamando_llm_direcao")
    direcao = await chamar_llm_direcao(req.conceito, req.cores)

    update_job(job_id, progresso=2, etapa="chamando_llm_exploracao")
    exploracao = await chamar_llm_exploracao(req.conceito, req.cores)

    update_job(job_id, progresso=3, etapa="mapeando_locus")
    locus_map = await mapear_locus(req.conceito, req.cores) if req.usar_locus else {}

    update_job(job_id, status="concluido", resultado={
        "direcao_arte": direcao,
        "exploracao_prompts": exploracao,
        "locus_map": locus_map,
        "cores_usadas": req.cores,
    })

@app.post("/explorar-direcao")
@app.post("/explorar-estetica", include_in_schema=False)
async def explorar_direcao(request: Request):
    payload = await request.json()
    if "brief" in payload or "estetica" in payload or "quantidade" in payload:
        try:
            return await explorar_prompts_legado(ExploracaoDirecaoRequest.model_validate(payload))
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=exc.errors()) from exc
    try:
        req = DirecaoRequest.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc
    direcao = await chamar_llm_direcao(req.conceito, req.cores)
    exploracao = await chamar_llm_exploracao(req.conceito, req.cores)
    locus_map = await mapear_locus(req.conceito, req.cores) if req.usar_locus else {}
    return {"direcao_arte": direcao, "exploracao_prompts": exploracao, "locus_map": locus_map, "cores_usadas": req.cores}

@app.post("/locus/explorar")
async def locus_explorar(req: LocusExplorerRequest):
    if req.estetica and req.estetica.upper() in LOCUS_COORDINATES:
        coords = LOCUS_COORDINATES[req.estetica.upper()]
        neighbors = encontrar_vizinhos_locus(coords, req.raio, req.top_k)
        return {"estetica": req.estetica, "coordenadas": coords, "vizinhos": neighbors}
    elif req.eixos:
        neighbors = encontrar_vizinhos_locus(req.eixos, req.raio, req.top_k)
        return {"coordenadas": req.eixos, "vizinhos": neighbors}
    return {"eixos_disponiveis": list(LOCUS_AXES.keys()), "esteticas_mapeadas": len(LOCUS_COORDINATES)}

def encontrar_vizinhos_locus(alvo: Dict[str, float], raio: float, top_k: int) -> List[Dict]:
    resultados = []
    for nome, coords in LOCUS_COORDINATES.items():
        dist = 0.0
        comum = 0
        for eixo, val in alvo.items():
            if eixo in coords:
                dist += abs(val - coords[eixo])
                comum += 1
        if comum > 0:
            dist /= comum
            if dist <= raio:
                resultados.append({"estetica": nome, "distancia": round(dist, 3), "coordenadas": coords})
    resultados.sort(key=lambda x: x["distancia"])
    return resultados[:top_k]

async def chamar_llm_direcao(conceito: str, cores: str) -> dict:
    try:
        import httpx
        async with httpx.AsyncClient(timeout=60.0) as client:
            prompt = f"""Você é um Diretor de Arte sênior para moda editorial.
Conceito: {conceito}
Paleta de 4 materiais físicos (não hex): {cores}
Retorne JSON com: tema_central, mood_board_keywords (list), referencias_visuais (list), composicao_sugerida, iluminacao, camera_lente, locus_sugerido (eixos)."""
            base_llm = os.getenv("LLM_BASE_URL", "http://127.0.0.1:8082/v1").rstrip("/")
            resp = await client.post(
                f"{base_llm}/chat/completions",
                json={"model": os.getenv("LLM_MODEL") or "local", "messages": [{"role": "user", "content": prompt}], "temperature": 0.7, "max_tokens": 1500},
            )
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            return json.loads(content)
    except Exception as e:
        return {"erro": str(e), "fallback": "direcao_padrao"}

async def chamar_llm_exploracao(conceito: str, cores: str) -> list:
    try:
        import httpx
        async with httpx.AsyncClient(timeout=60.0) as client:
            prompt = f"""Gere 12 prompts de exploração visual para: {conceito}
Paleta (materiais físicos): {cores}
Formato: lista JSON de strings, prontos para Midjourney/Kittl/FLUX.
Inclua variações: hero, detail, movement, atmosphere, architectural, experimental."""
            base_llm = os.getenv("LLM_BASE_URL", "http://127.0.0.1:8082/v1").rstrip("/")
            resp = await client.post(
                f"{base_llm}/chat/completions",
                json={"model": os.getenv("LLM_MODEL") or "local", "messages": [{"role": "user", "content": prompt}], "temperature": 0.8, "max_tokens": 2000},
            )
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            return json.loads(content)
    except Exception as e:
        return [f"Erro ao gerar exploração: {e}"]

async def mapear_locus(conceito: str, cores: str) -> dict:
    try:
        import httpx
        async with httpx.AsyncClient(timeout=30.0) as client:
            prompt = f"""Mapeie o conceito no sistema LOCUS (4 eixos principais).
Conceito: {conceito}
Paleta: {cores}
Eixos disponíveis: {', '.join(LOCUS_AXES.keys())}
Retorne JSON: {{"eixos": {{"EIXO": 0.0-1.0}}, "esteticas_proximas": ["NOME1", "NOME2"]}}"""
            base_llm = os.getenv("LLM_BASE_URL", "http://127.0.0.1:8082/v1").rstrip("/")
            resp = await client.post(
                f"{base_llm}/chat/completions",
                json={"model": os.getenv("LLM_MODEL") or "local", "messages": [{"role": "user", "content": prompt}], "temperature": 0.5, "max_tokens": 800},
            )
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            return json.loads(content)
    except Exception:
        return {}

# ============================================================================
# TAB 04 - ESTÚDIO DE VÍDEO (FFmpeg)
# ============================================================================

@app.post("/gerar-video")
async def gerar_video(req: VideoRequest, background_tasks: BackgroundTasks):
    job_id = create_job("video", 4)
    update_job(job_id, pasta=req.pasta, formato=req.formato, duracao=req.duracao, fps=req.fps, crf=req.crf, transicao=req.transicao)
    background_tasks.add_task(run_video_job, job_id, req)
    return {"job_id": job_id, "status": "iniciado"}

async def run_video_job(job_id: str, req: VideoRequest):
    job_file = pathlib.Path(f"jobs/{job_id}.json")
    pasta = pathlib.Path(req.pasta).expanduser().resolve()

    if not pasta.is_dir():
        update_job(job_id, status="erro", erro=f"Pasta não encontrada: {pasta}")
        return

    imgs = sorted([f for f in pasta.iterdir() if f.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}])
    if not imgs:
        update_job(job_id, status="erro", erro="Nenhuma imagem encontrada na pasta")
        return

    update_job(job_id, progresso=1, etapa="coletando_imagens", total_imagens=len(imgs))

    aspect_map = {"9:16": (1080, 1920), "16:9": (1920, 1080), "4:5": (1080, 1350), "1:1": (1080, 1080)}
    res_w, res_h = aspect_map.get(req.formato, (1080, 1920))

    concat_file = pathlib.Path(f"jobs/{job_id}_concat.txt")
    with concat_file.open("w", encoding="utf-8") as f:
        for img in imgs:
            f.write(f"file '{img.resolve()}'\n")
            f.write(f"duration {req.duracao}\n")
        f.write(f"file '{imgs[-1].resolve()}'\n")

    update_job(job_id, progresso=2, etapa="preparando_ffmpeg")

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        # Um raise aqui ficaria FORA do try abaixo e escaparia do background
        # task, deixando o job travado para sempre em "preparando_ffmpeg".
        update_job(job_id, status="erro", erro="ffmpeg não encontrado no PATH; instale o FFmpeg e reinicie o servidor")
        return

    output_file = pathlib.Path(f"jobs/{job_id}_output.mp4")

    # pad's w/h are plain expressions, unlike scale's — they can't take the
    # combined "WxH" shorthand, so width and height are passed separately here.
    base_vf = f"scale={res_w}:{res_h}:force_original_aspect_ratio=decrease,pad={res_w}:{res_h}:(ow-iw)/2:(oh-ih)/2:color=black,fps={req.fps},format=yuv420p"
    if req.transicao == "fade":
        vf = f"{base_vf},fade=t=in:st=0:d=0.5,fade=t=out:st={len(imgs)*req.duracao-0.5}:d=0.5"
    else:
        vf = base_vf

    cmd = [
        str(ffmpeg_bin), "-y",
        "-f", "concat", "-safe", "0",
        "-i", str(concat_file),
        "-vf", vf,
        "-c:v", "libx264", "-preset", "medium", "-crf", str(req.crf),
        "-pix_fmt", "yuv420p",
        str(output_file)
    ]

    update_job(job_id, progresso=3, etapa="renderizando_ffmpeg")

    try:
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        stdout, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(stderr.decode("utf-8", errors="ignore"))

        update_job(job_id, progresso=4, etapa="concluido", status="concluido", resultado={"output": str(output_file.resolve())})
    except Exception as e:
        update_job(job_id, status="erro", erro=str(e))

# ============================================================================
# JOB MANAGEMENT
# ============================================================================

@app.get("/jobs")
async def list_jobs():
    return {"jobs": [j.model_dump() for j in JOBS.values()]}

@app.get("/progresso/{job_id}")
async def progresso_job(job_id: str, page: int = Query(default=1, ge=1), page_size: int = Query(default=10, ge=1, le=50)):
    if job_id in curation_jobs:
        snapshot = dict(curation_jobs[job_id])
        items = snapshot.get("items")
        if isinstance(items, list):
            start = (page - 1) * page_size
            snapshot.update(items_total=len(items), items_page=page, items_page_size=page_size, items=items[start:start + page_size])
        return snapshot
    if job_id not in JOBS:
        raise HTTPException(status_code=404, detail="Job não encontrado")
    return JOBS[job_id].model_dump()

@app.delete("/jobs/{job_id}")
async def delete_job(job_id: str):
    if job_id in JOBS:
        del JOBS[job_id]
        return {"status": "deletado"}
    raise HTTPException(status_code=404, detail="Job não encontrado")

# ============================================================================
# SLOT TEMPLATES, TAXONOMY & LOCUS ENDPOINTS
# ============================================================================

@app.get("/slot-templates")
async def get_slot_templates():
    return {"templates": SLOT_PROMPT_TEMPLATES, "ordem_fixa": FIXED_SLOT_ORDER, "default_cores": DEFAULT_CORES}

@app.get("/locus/eixos")
async def get_locus_eixos():
    return {"eixos": LOCUS_AXES, "esteticas_mapeadas": len(LOCUS_COORDINATES)}

@app.get("/locus/estetica/{nome}")
async def get_locus_estetica(nome: str):
    nome_upper = nome.upper()
    if nome_upper in LOCUS_COORDINATES:
        return {"estetica": nome, "coordenadas": LOCUS_COORDINATES[nome_upper]}
    raise HTTPException(status_code=404, detail="Estética não mapeada")

@app.get("/taxonomy/esteticas")
async def get_taxonomy_esteticas():
    tax = _carregar_taxonomia()
    esteticas = [
        {"numero": d["numero"], "nome": nome, "n_substyles": len(d["substyles"])}
        for nome, d in sorted(tax.items(), key=lambda kv: int(kv[1]["numero"]))
    ]
    return {"esteticas": esteticas, "total": len(esteticas)}


@app.get("/taxonomy/nomes")
async def get_taxonomy_nomes():
    """Return ALL 1001 aesthetics as a flat list for autocomplete/search.
    Each item: {numero, nome, nome_pt}. Sorted by numero."""
    tax = _carregar_taxonomia()
    nomes = [
        {"numero": d["numero"], "nome": d["nome"], "nome_pt": d["nome_pt"]}
        for nome, d in sorted(tax.items(), key=lambda kv: int(kv[1]["numero"]))
    ]
    return {"nomes": nomes, "total": len(nomes)}


@app.get("/taxonomy/entry/{estetica}")
async def get_taxonomy_entry(estetica: str):
    """Get a single taxonomy entry by aesthetic name (case-insensitive)."""
    tax = _carregar_taxonomia()
    key = estetica.strip().upper()
    if key not in tax:
        # Try case-insensitive match on nome
        for nome, d in tax.items():
            if d["nome"].upper() == key:
                return d
        raise HTTPException(status_code=404, detail=f"Estética não encontrada: {estetica}")
    return tax[key]


@app.post("/taxonomy/update-notion-url")
async def update_notion_url(body: Dict[str, Any]):
    """Update the Notion URL for an aesthetic by providing the page_id.
    Reconstructs the full Notion URL and updates the taxonomy file."""
    import re
    estetica = body.get("estetica", "").strip().upper()
    page_id = body.get("page_id", "").strip()
    
    if not estetica or not page_id:
        raise HTTPException(status_code=400, detail="estetica e page_id são obrigatórios")
    
    # Validate UUID format
    if not re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", page_id):
        raise HTTPException(status_code=400, detail="page_id deve ser UUID válido com hífens")
    
    # Convert to Notion URL format (32 hex chars without hyphens)
    notion_id = page_id.replace("-", "")
    notion_url = f"https://www.notion.so/{notion_id}"
    
    # Update the taxonomy file using the same path resolution as load_taxonomy
    taxonomy_path = editorial.taxonomy_path()
    if not taxonomy_path.exists():
        raise HTTPException(status_code=500, detail=f"Arquivo de taxonomia não encontrado: {taxonomy_path}")
    
    content = taxonomy_path.read_text(encoding="utf-8-sig")
    
    # Find and replace the entry for this aesthetic
    # Pattern: N° {number} · {NAME} | ... · PT: ... **Notion:** https://...
    lines = content.split('\n')
    updated = False
    
    for i, line in enumerate(lines):
        if line.strip().startswith('N°') and estetica in line.upper():
            # Found the aesthetic header, now find the Notion line in the next few lines
            for j in range(i, min(i + 20, len(lines))):
                if '**Notion:**' in lines[j]:
                    # Replace the URL
                    lines[j] = re.sub(r'https://\S+', notion_url, lines[j])
                    updated = True
                    break
            if updated:
                break
    
    if not updated:
        raise HTTPException(status_code=404, detail=f"Entrada da estética não encontrada no arquivo de taxonomia: {estetica}")
    
    taxonomy_path.write_text('\n'.join(lines), encoding="utf-8-sig")
    
    # Invalidate cache
    global _TAXONOMIA_CACHE
    _TAXONOMIA_CACHE = {}
    
    return {"estetica": estetica, "page_id": page_id, "notion_url": notion_url}


@app.post("/taxonomy/reload")
async def reload_taxonomy():
    """Force reload of taxonomy cache."""
    global _TAXONOMIA_CACHE
    _TAXONOMIA_CACHE = {}
    _carregar_taxonomia()
    return {"status": "reloaded"}


@app.post("/taxonomy/resolver-range")
async def resolver_range(body: Dict[str, Any]):
    """Resolve a range by aesthetic names (not numbers).
    Input: {start_nome: "Aeropunk", end_nome: "Avant-Garde"}
    Output: {start_num: 42, end_num: 67, count: 26, esteticas: [{numero, nome}, ...]}"""
    tax = _carregar_taxonomia()
    start_nome = (body.get("start_nome") or "").strip().upper()
    end_nome = (body.get("end_nome") or "").strip().upper()

    if not start_nome or not end_nome:
        raise HTTPException(status_code=422, detail="start_nome e end_nome são obrigatórios")

    # Build ordered list by numero
    ordered = sorted(tax.items(), key=lambda kv: int(kv[1]["numero"]))
    nomes_ordenados = [nome for nome, _ in ordered]

    if start_nome not in nomes_ordenados:
        raise HTTPException(status_code=404, detail=f"Estética inicial não encontrada: {start_nome}")
    if end_nome not in nomes_ordenados:
        raise HTTPException(status_code=404, detail=f"Estética final não encontrada: {end_nome}")

    start_idx = nomes_ordenados.index(start_nome)
    end_idx = nomes_ordenados.index(end_nome)

    if start_idx > end_idx:
        raise HTTPException(status_code=422, detail="start_nome deve vir antes de end_nome na ordem numérica")

    esteticas_range = []
    for i in range(start_idx, end_idx + 1):
        nome = nomes_ordenados[i]
        d = tax[nome]
        esteticas_range.append({"numero": d["numero"], "nome": nome})

    return {
        "start_num": int(esteticas_range[0]["numero"]),
        "end_num": int(esteticas_range[-1]["numero"]),
        "count": len(esteticas_range),
        "esteticas": esteticas_range,
    }


# ============================================================================
# RANGE OPERATIONS JOB TYPES
# ============================================================================

@app.post("/range/preview")
async def range_preview(req: CuradoriaRequest):
    """Read-only bounded range inventory; never creates FINAL folders."""
    if not req.start_nome or not req.end_nome:
        raise HTTPException(status_code=422, detail="Informe as estéticas inicial e final")
    try:
        entries = editorial.resolve_range(req.start_nome, req.end_nome)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    report = []
    for entry in entries:
        try:
            folder = editorial.resolve_aesthetic_folder(req.pasta_raiz, entry["nome"])
            destination, slots = editorial.curated_inventory(folder, entry["nome"])
            filled = sum(slot["preenchido"] or bool(slot["conflitos"]) for slot in slots)
            conflicts = sum(bool(slot["conflitos"]) for slot in slots)
            report.append({"numero": entry["numero"], "nome": entry["nome"], "pasta_final": str(destination), "slots_preenchidos": filled, "slots_total": len(slots), "slots_faltantes": len(slots) - filled, "conflitos": conflicts})
        except (ValueError, FileNotFoundError) as exc:
            report.append({"numero": entry["numero"], "nome": entry["nome"], "erro": str(exc), "slots_preenchidos": 0, "slots_total": len(entry["substyles"]) + 9, "slots_faltantes": len(entry["substyles"]) + 9, "conflitos": 0})
    return {"total": len(report), "esteticas": report, "dry_run": True}


class RangeOperationRequest(BaseModel):
    start_nome: str
    end_nome: str
    operacao: str  # "gerar_imagens" | "curadoria" | "revisao" | "aprovar" | "publicar_notion" | "organizar_final" | "classificar_brutos"
    # Generation params
    motor: str = "gemini"
    modelo: str = DEFAULT_IMAGE_MODEL
    aspect_ratio: str = DEFAULT_IMAGE_ASPECT_RATIO
    dry_run: bool = False
    # Curadoria params
    criterio: str = "Rejeite defeitos anatômicos (mãos/dedos/rosto distorcidos), marca d'água, texto indesejado ou desfoque. Aprove apenas imagens nítidas e coerentes com a estética."
    meta: int = Field(default=20, ge=1, le=9999)
    usar_vision: bool = True
    # organizar_final params: also approve + convert to WebP (which generates/
    # caches alt-text) right after organizing each aesthetic, so the range
    # ends fully ready for "Publicar no Notion" instead of just deduped.
    pos_processar_webp: bool = False
    # Common
    pasta_raiz: str = Field(default_factory=_default_pasta_raiz)
    cores: Optional[str] = None

    @field_validator("modelo")
    @classmethod
    def gemini_only(cls, value):
        if value not in IMAGE_MODELS:
            raise ValueError("Use um modelo Gemini de imagem atual; Imagen foi descontinuado")
        return value

    @field_validator("aspect_ratio")
    @classmethod
    def formato_valido(cls, value):
        if value not in IMAGE_ASPECT_RATIOS:
            raise ValueError(f"Formato de imagem não suportado: {value}")
        return value


@app.post("/range/operacao")
async def range_operacao(req: RangeOperationRequest, background_tasks: BackgroundTasks):
    """Start a range operation job (generate/curate/review/approve/publish)."""
    # Resolve range first
    tax = _carregar_taxonomia()
    ordered = sorted(tax.items(), key=lambda kv: int(kv[1]["numero"]))
    nomes_ordenados = [nome for nome, _ in ordered]

    try:
        start_nome = editorial.resolver_nome_por_numero(req.start_nome).strip().upper()
        end_nome = editorial.resolver_nome_por_numero(req.end_nome).strip().upper()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if start_nome not in nomes_ordenados or end_nome not in nomes_ordenados:
        raise HTTPException(status_code=404, detail="Estética inicial ou final não encontrada")

    start_idx = nomes_ordenados.index(start_nome)
    end_idx = nomes_ordenados.index(end_nome)

    if start_idx > end_idx:
        raise HTTPException(status_code=422, detail="start_nome deve vir antes de end_nome")

    esteticas_nomes = [nomes_ordenados[i] for i in range(start_idx, end_idx + 1)]
    total = len(esteticas_nomes)

    job_id = create_job(f"range_{req.operacao}", total)
    update_job(job_id,
        start_nome=req.start_nome,
        end_nome=req.end_nome,
        operacao=req.operacao,
        motor=req.motor,
        modelo=req.modelo,
        criterio=req.criterio,
        meta=req.meta,
        usar_vision=req.usar_vision,
        pasta_raiz=req.pasta_raiz,
        cores=req.cores,
        esteticas_nomes=esteticas_nomes,
        checkpoint={"current_index": 0, "completed": [], "failed": []}
    )

    # Dispatch to appropriate handler
    if req.operacao == "gerar_imagens":
        background_tasks.add_task(run_range_gerar_imagens_job, job_id, req, esteticas_nomes)
    elif req.operacao == "curadoria":
        background_tasks.add_task(run_range_curadoria_job, job_id, req, esteticas_nomes)
    elif req.operacao == "aprovar":
        background_tasks.add_task(run_range_aprovar_job, job_id, req, esteticas_nomes)
    elif req.operacao == "publicar_notion":
        background_tasks.add_task(run_range_publicar_notion_job, job_id, req, esteticas_nomes)
    elif req.operacao == "organizar_final":
        background_tasks.add_task(run_range_organizar_final_job, job_id, req, esteticas_nomes)
    elif req.operacao == "classificar_brutos":
        background_tasks.add_task(run_range_classificar_brutos_job, job_id, req, esteticas_nomes)
    else:
        update_job(job_id, status="erro", erro=f"Operação desconhecida: {req.operacao}")
        raise HTTPException(status_code=422, detail=f"Operação não suportada: {req.operacao}")

    return {"job_id": job_id, "status": "iniciado", "total": total, "esteticas": esteticas_nomes}


async def run_range_gerar_imagens_job(job_id: str, req: RangeOperationRequest, esteticas_nomes: List[str]):
    """Generate only empty FINAL slots with Gemini's generate_content API."""
    from gemini_image_generator import generate_missing_slots
    if req.motor not in {"gemini", "vertexai"}:
        update_job(job_id, status="erro", erro="Somente o motor Gemini está disponível nesta operação")
        return
    for idx, estetica in enumerate(esteticas_nomes):
        update_job(job_id, progresso=idx, concluida=estetica)
        checkpoint = getattr(JOBS[job_id], "checkpoint", {"completed": [], "failed": []})
        try:
            pasta = _resolver_pasta_estetica(req.pasta_raiz, estetica)
            destino, slots = editorial.curated_inventory(pasta, estetica, create=not req.dry_run)
            conflicts = [slot for slot in slots if len(slot["conflitos"]) > 1]
            if conflicts:
                raise RuntimeError(f"Resolva conflitos de imagens antes de gerar: {', '.join(slot['slot_name'] for slot in conflicts)}")
            if req.dry_run:
                checkpoint["completed"].append({"estetica": estetica, "faltantes": sum(not slot["preenchido"] and not slot["conflitos"] for slot in slots), "dry_run": True})
                checkpoint["current_index"] = idx + 1
                update_job(job_id, checkpoint=checkpoint)
                continue
            missing = [slot for slot in slots if not slot["preenchido"] and not slot["conflitos"]]
            from gerar_lote_referencias import references_for
            result = await generate_missing_slots(missing, destino, req.modelo, references_for(editorial.taxonomy_entry(estetica)), aspect_ratio=req.aspect_ratio)
            checkpoint["completed"].append({"estetica": estetica, **result})
        except Exception as exc:
            checkpoint["failed"].append({"estetica": estetica, "erro": str(exc)})
        checkpoint["current_index"] = idx + 1
        update_job(job_id, checkpoint=checkpoint)
    update_job(job_id, status="concluido", progresso=len(esteticas_nomes), resultado={"checkpoint": getattr(JOBS[job_id], "checkpoint", {})})


async def run_range_curadoria_job(job_id: str, req: RangeOperationRequest, esteticas_nomes: List[str]):
    from curadoria_editorial import curate_aesthetic
    relatorio = []
    for idx, estetica in enumerate(esteticas_nomes):
        update_job(job_id, progresso=idx, concluida=estetica)
        try:
            report = await curate_aesthetic(req.pasta_raiz, estetica, req.criterio, req.meta, req.usar_vision, _analisar_imagem_gemini, dry_run=req.dry_run)
            relatorio.append(report)
            checkpoint = getattr(JOBS[job_id], "checkpoint", {"completed": [], "failed": []})
            checkpoint["completed"].append({"estetica": estetica, "faltantes": len(report["slots_faltantes"])})
        except Exception as exc:
            checkpoint = getattr(JOBS[job_id], "checkpoint", {"completed": [], "failed": []})
            checkpoint["failed"].append({"estetica": estetica, "erro": str(exc)})
        checkpoint["current_index"] = idx + 1
        update_job(job_id, checkpoint=checkpoint)
    update_job(job_id, status="concluido", progresso=len(esteticas_nomes), resultado={"relatorio": relatorio})


async def run_range_aprovar_job(job_id: str, req: RangeOperationRequest, esteticas_nomes: List[str]):
    for idx, estetica in enumerate(esteticas_nomes):
        update_job(job_id, progresso=idx, concluida=estetica)
        checkpoint = getattr(JOBS[job_id], 'checkpoint', {'completed': [], 'failed': []})
        try:
            await aprovar_pasta(estetica, PastaEsteticaRequest(pasta_raiz=req.pasta_raiz))
            checkpoint['completed'].append(estetica)
        except Exception as exc:
            checkpoint['failed'].append({'estetica': estetica, 'erro': str(exc)})
        checkpoint['current_index'] = idx + 1
        update_job(job_id, checkpoint=checkpoint)
    update_job(job_id, status='concluido', progresso=len(esteticas_nomes), resultado={'checkpoint': checkpoint})


async def run_range_publicar_notion_job(job_id: str, req: RangeOperationRequest, esteticas_nomes: List[str]):
    for idx, estetica in enumerate(esteticas_nomes):
        update_job(job_id, progresso=idx, concluida=estetica)
        checkpoint = getattr(JOBS[job_id], 'checkpoint', {'completed': [], 'failed': []})
        try:
            result = await publicar_notion(estetica, PastaEsteticaRequest(pasta_raiz=req.pasta_raiz))
            checkpoint['completed'].append({'estetica': estetica, **result})
        except Exception as exc:
            checkpoint['failed'].append({'estetica': estetica, 'erro': str(exc)})
        checkpoint['current_index'] = idx + 1
        update_job(job_id, checkpoint=checkpoint)
    update_job(job_id, status='concluido', progresso=len(esteticas_nomes), resultado={'checkpoint': checkpoint})


async def run_range_organizar_final_job(job_id: str, req: RangeOperationRequest, esteticas_nomes: List[str]):
    """Batch "Organizar e Higienizar _FINAL": runs the exact same safe
    per-aesthetic pipeline as the individual button (dedupe by content hash ->
    rename every surviving file to its canonical SEO name, keeping up to
    MAX_IMAGES_PER_SLOT real variants per slot for manual review in the
    grid -> archive duplicates to _substituidas, never deleting anything)
    across a whole taxonomy range, in order, one aesthetic at a time, with
    per-aesthetic checkpoint/progress for the LIVE MONITOR. When
    req.pos_processar_webp is set, each aesthetic is also approved and
    converted to SEO WebP right after being organized — which generates and
    caches its alt-text — so the whole range ends ready for "Publicar no
    Notion" instead of merely deduplicated."""
    for idx, estetica in enumerate(esteticas_nomes):
        update_job(job_id, progresso=idx, concluida=estetica)
        checkpoint = getattr(JOBS[job_id], "checkpoint", {"completed": [], "failed": []})
        try:
            pasta_estetica = _resolver_pasta_estetica(req.pasta_raiz, estetica)
            resultado = await _organizar_pasta_final(pasta_estetica, estetica)
            item = {
                "estetica": estetica,
                "duplicatas_arquivadas": len(resultado["duplicatas_arquivadas"]),
                "arquivos_renomeados": len(resultado["arquivos_renomeados"]),
            }
            if req.pos_processar_webp:
                pasta = editorial.final_folder(pasta_estetica, estetica)
                aprovacao = _aprovar_pasta(pasta, estetica, exigir_completo=False)
                conversao = await _converter_slots_para_webp(pasta, estetica, aprovacao.pop("slots"))
                item["webp_convertidos"] = sum(1 for r in conversao.get("resultados", []) if r.get("status") == "convertido")
            checkpoint["completed"].append(item)
        except Exception as exc:
            checkpoint["failed"].append({"estetica": estetica, "erro": str(exc)})
        checkpoint["current_index"] = idx + 1
        update_job(job_id, checkpoint=checkpoint)
    update_job(job_id, status="concluido", progresso=len(esteticas_nomes), resultado={"checkpoint": checkpoint})


async def run_range_classificar_brutos_job(job_id: str, req: RangeOperationRequest, esteticas_nomes: List[str]):
    """Batch "Classificar e Organizar Arquivos Brutos": acha arquivos com nome
    não-canônico já dentro de cada pasta _FINAL da faixa (downloads jogados
    direto na pasta em vez de passarem pela curadoria), deduplica por hash
    antes de gastar qualquer chamada de visão, classifica cada sobrevivente
    por slot via Gemini/Vertex Express (miniatura 512px/q80, concorrência
    controlada) e renomeia pro padrão canônico — respeitando até
    MAX_IMAGES_PER_SLOT variantes reais por slot e mandando o excedente para
    _revisar, nunca apagando nada. Roda uma estética por vez, em ordem,
    com checkpoint por estética para o LIVE MONITOR."""
    for idx, estetica in enumerate(esteticas_nomes):
        update_job(job_id, progresso=idx, concluida=estetica)
        checkpoint = getattr(JOBS[job_id], "checkpoint", {"completed": [], "failed": []})
        try:
            pasta_estetica = _resolver_pasta_estetica(req.pasta_raiz, estetica)
            resultado = await _classificar_arquivos_brutos(pasta_estetica, estetica)
            checkpoint["completed"].append({
                "estetica": estetica,
                "duplicatas_pre_visao": len(resultado["duplicatas_pre_visao"]),
                "arquivos_brutos_encontrados": resultado["arquivos_brutos_encontrados"],
                "classificados": len(resultado["classificados"]),
                "nao_classificados": len(resultado["nao_classificados"]),
                "erros_classificacao": len(resultado["erros_classificacao"]),
                "duplicatas_arquivadas": len(resultado["duplicatas_arquivadas"]),
                "arquivos_renomeados": len(resultado["arquivos_renomeados"]),
            })
        except Exception as exc:
            checkpoint["failed"].append({"estetica": estetica, "erro": str(exc)})
        checkpoint["current_index"] = idx + 1
        update_job(job_id, checkpoint=checkpoint)
    update_job(job_id, status="concluido", progresso=len(esteticas_nomes), resultado={"checkpoint": checkpoint})

# ============================================================================
# 04. SANEAMENTO GLOBAL (Passo 1 do workflow) + MULTI-PROVEDOR DE VISÃO
# ============================================================================

class SaneamentoRequest(BaseModel):
    pasta_raiz: str = ""
    incluir_final: bool = False
    usar_vision: bool = False
    limite_vision: int = 30
    limite_esteticas: Optional[int] = None
    inicio_esteticas: int = 1
    dry_run: bool = True


@app.get("/curation/provedores")
async def curation_provedores_status():
    """Status da cadeia de visão (Gemini / Ollama / OpenAI-compat) para a UI."""
    import curation_providers

    return curation_providers.status_provedores()


@app.post("/curation/testar")
async def curation_provedores_testar():
    """Roda um PNG 8x8 pela cadeia — confirma qual provedor está respondendo."""
    import curation_providers

    return await curation_providers.testar_provedores()


@app.post("/saneamento/preview")
async def saneamento_preview(req: SaneamentoRequest):
    """Passo 1 (leitura): o que está fora do lugar, sem mover nada."""
    raiz = req.pasta_raiz.strip() or _default_pasta_raiz()
    try:
        return await saneamento.plano_saneamento(
            raiz, req.incluir_final, req.usar_vision, req.limite_vision, None, req.limite_esteticas,
            inicio_esteticas=req.inicio_esteticas,
        )
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/saneamento/aplicar")
async def saneamento_aplicar(req: SaneamentoRequest, background_tasks: BackgroundTasks):
    """Passo 1 (execução): move com rastro no _move_log.json (reversível)."""
    raiz = req.pasta_raiz.strip() or _default_pasta_raiz()
    job_id = create_job(f"saneamento {pathlib.Path(raiz).name}", 1)
    background_tasks.add_task(_run_saneamento_job, job_id, req, raiz)
    return {"job_id": job_id, "status": "iniciado"}


async def _run_saneamento_job(job_id: str, req: SaneamentoRequest, raiz: str):
    update_job(job_id, progresso=0, total=0, etapa="triagem_e_movimentacao")

    def _reportar(concluidas: int, total: int) -> None:
        update_job(job_id, progresso=concluidas, total=total, etapa="triagem_e_movimentacao")

    try:
        resultado = await saneamento.aplicar_saneamento(
            raiz,
            dry_run=req.dry_run,
            incluir_final=req.incluir_final,
            usar_vision=req.usar_vision,
            limite_vision=req.limite_vision,
            limite_esteticas=req.limite_esteticas,
            inicio_esteticas=req.inicio_esteticas,
            on_progresso=_reportar,
        )
        update_job(job_id, status="concluido", resultado=resultado)
    except Exception as exc:
        update_job(job_id, status="erro", erro=str(exc))


@app.post("/saneamento/reverter")
async def saneamento_reverter(req: SaneamentoRequest):
    """Desfaz os movimentos registrados nos _move_log.json do acervo."""
    raiz = req.pasta_raiz.strip() or _default_pasta_raiz()
    try:
        return await saneamento.reverter_saneamento(raiz)
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# === CONTINUA_ENDPOINTS_1 ===

# ============================================================================
# 05. CURADORIA EDITORIAL INTELIGENTE (Passo 2 do workflow)
# raiz + _ex-FINAL + _FINAL avaliadas por slot, com fallback multi-provedor
# ============================================================================

class CuradoriaInteligenteRequest(BaseModel):
    estetica: str = ""          # nome OU número da taxonomia
    pasta_raiz: str = ""
    criterio: str = ""
    meta: int = 60
    usar_vision: bool = True
    dry_run: bool = False
    incluir_ex_final: bool = True
    modo: str = "preencher"     # preencher | substituir


class CuradoriaInteligenteRangeRequest(BaseModel):
    start_nome: str
    end_nome: str
    pasta_raiz: str = ""
    criterio: str = ""
    meta: int = 60
    usar_vision: bool = True
    dry_run: bool = False
    incluir_ex_final: bool = True
    modo: str = "preencher"


async def _audit_cadeia_multi(caminho, slots, criterio):
    """Auditoria de visão pela CADEIA multi-provedor (Gemini -> Ollama -> compat)."""
    import curation_providers

    nome_estetica = ""
    if slots:
        nome_estetica = editorial._slot_aesthetic_name(slots[0])
    return await curation_providers.auditar_imagem(
        pathlib.Path(caminho), slots, criterio, nome_estetica=nome_estetica
    )


@app.post("/curadoria-inteligente")
async def curadoria_inteligente_endpoint(req: CuradoriaInteligenteRequest, background_tasks: BackgroundTasks):
    nome = editorial.resolver_nome_por_numero(req.estetica) if req.estetica.strip() else ""
    if not nome:
        raise HTTPException(status_code=422, detail="Informe a estética por nome ou número")
    raiz = req.pasta_raiz.strip() or _default_pasta_raiz()
    job_id = create_job(f"curadoria inteligente {nome}", 1)
    background_tasks.add_task(_run_curadoria_inteligente_job, job_id, req, nome, raiz)
    return {"job_id": job_id, "status": "iniciado", "estetica": nome}


async def _run_curadoria_inteligente_job(job_id: str, req: CuradoriaInteligenteRequest, nome: str, raiz: str):
    from curadoria_editorial import curadoria_inteligente

    update_job(job_id, progresso=0, etapa="curadoria_editorial")
    try:
        audit = _audit_cadeia_multi if req.usar_vision else _analisar_imagem_gemini
        report = await curadoria_inteligente(
            raiz, nome, req.criterio or DEFAULT_CRITERION, req.meta, audit,
            dry_run=req.dry_run, incluir_ex_final=req.incluir_ex_final, modo=req.modo,
        )
        update_job(job_id, status="concluido", progresso=1, resultado={"relatorio": report})
    except Exception as exc:
        update_job(job_id, status="erro", erro=str(exc))


@app.post("/range/curadoria-inteligente")
async def range_curadoria_inteligente(req: CuradoriaInteligenteRangeRequest, background_tasks: BackgroundTasks):
    """Passo 2 em faixa inclusiva (ex.: da estética 29 até a 1001), por nome ou número."""
    tax = _carregar_taxonomia()
    ordered = sorted(tax.items(), key=lambda kv: int(kv[1]["numero"]))
    nomes_ordenados = [nome for nome, _ in ordered]
    try:
        start = editorial.resolver_nome_por_numero(req.start_nome).upper()
        end = editorial.resolver_nome_por_numero(req.end_nome).upper()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if start not in nomes_ordenados or end not in nomes_ordenados:
        raise HTTPException(status_code=404, detail="Estética inicial ou final não encontrada")
    idx0, idx1 = nomes_ordenados.index(start), nomes_ordenados.index(end)
    if idx0 > idx1:
        raise HTTPException(status_code=422, detail="start_nome deve vir antes de end_nome")
    esteticas = nomes_ordenados[idx0 : idx1 + 1]
    job_id = create_job(f"range_curadoria_inteligente {start}->{end}", len(esteticas))
    update_job(
        job_id,
        esteticas_nomes=esteticas,
        pasta_raiz=req.pasta_raiz,
        checkpoint={"current_index": 0, "completed": [], "failed": []},
    )
    background_tasks.add_task(_run_range_curadoria_inteligente_job, job_id, req, esteticas)
    return {"job_id": job_id, "status": "iniciado", "total": len(esteticas), "esteticas": esteticas}


async def _run_range_curadoria_inteligente_job(job_id: str, req: CuradoriaInteligenteRangeRequest, esteticas: List[str]):
    from curadoria_editorial import curadoria_inteligente

    relatorio = []
    for idx, estetica in enumerate(esteticas):
        update_job(job_id, progresso=idx, concluida=estetica)
        checkpoint = getattr(JOBS[job_id], "checkpoint", {"completed": [], "failed": []})
        try:
            audit = _audit_cadeia_multi if req.usar_vision else _analisar_imagem_gemini
            report = await curadoria_inteligente(
                req.pasta_raiz, estetica, req.criterio or DEFAULT_CRITERION, req.meta, audit,
                dry_run=req.dry_run, incluir_ex_final=req.incluir_ex_final, modo=req.modo,
            )
            relatorio.append(report)
            checkpoint["completed"].append({"estetica": estetica, "faltantes": len(report["slots_faltantes"])})
        except Exception as exc:
            checkpoint = getattr(JOBS[job_id], "checkpoint", {"completed": [], "failed": []})
            checkpoint["failed"].append({"estetica": estetica, "erro": str(exc)})
        checkpoint["current_index"] = idx + 1
        update_job(job_id, checkpoint=checkpoint)
    update_job(job_id, status="concluido", progresso=len(esteticas), resultado={"relatorio": relatorio})

# ============================================================================
# HEALTH CHECK
# ============================================================================

@app.get("/health")
async def health():
    return {"status": "ok", "service": "IDstudio Creative Engine", "version": "2.0.0"}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8080)