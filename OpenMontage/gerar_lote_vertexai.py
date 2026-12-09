#!/usr/bin/env python3
"""
Batch image generation for 1001 Aesthetics Encyclopedia using Google AI Studio (Gemini image models).

Backend: Google AI Studio (free tier) via GEMINI_API_KEY
Models: gemini-nano-banana-2.1 (default), gemini-3-pro-image, gemini-3.1-flash-image, gemini-2.5-flash-image

NOTE (2026-11): Imagen on the AI Studio / Gemini API key path has retired —
imagen-3.0-generate-002 and every other imagen-*-generate-* id now require
Vertex AI with a service account. This script stays on the plain
GEMINI_API_KEY path and generates through Gemini's native image models
instead (generate_content + image_config, not the Imagen :predict endpoint).
Same contract already used by tools/graphics/google_imagen.py in this repo —
see .agents/skills/provider-refresh-oct23/SKILL.md for the migration notes.

Auth: GEMINI_API_KEY from .env (get one at https://aistudio.google.com/apikey)

Usage:
    python gerar_lote_vertexai.py --test-one 050
    python gerar_lote_vertexai.py --start 50 --end 542
    python gerar_lote_vertexai.py --resume
    python gerar_lote_vertexai.py --resume --start 50 --end 542  # resume specific range

Free Tier Quotas (AI Studio):
    - Limits vary by Gemini image model; keep a conservative pace
      (default: 8s between generations — tune via AISTUDIO_GENERATION_INTERVAL_SECONDS)
    - Rate limit (429 per-minute) → exponential backoff, retry
    - Daily quota exhausted (429 with quota keywords) → stop, resume tomorrow
"""

import os
import sys
import json
import argparse
import re
import mimetypes
from pathlib import Path
from typing import Optional, Dict, List, Tuple, Any
from dataclasses import dataclass, asdict, field
import time
import asyncio
import random
import base64
from datetime import datetime, timezone

# Load .env early
from dotenv import load_dotenv
load_dotenv()


# ── Custom exceptions ────────────────────────────────────────────────────────

class DailyQuotaExhausted(Exception):
    """Raised when AI Studio daily quota is exhausted.
    Retrying today is pointless — wait until midnight UTC (21h Brasília).
    """
    pass


class PerMinuteRateLimit(Exception):
    """Raised when per-minute rate limit is hit (429 without daily quota keywords).
    Retry with exponential backoff.
    """
    pass


class AuthenticationError(Exception):
    """Raised when API key is invalid or missing."""
    pass


# ── Configuration ────────────────────────────────────────────────────────────

# Paths - UPDATE THESE FOR YOUR ENVIRONMENT
TAXONOMY_FILE = Path(r"E:\IDstudio\1001aesthetics_taxonomy.txt")
PALETTE_DIR = Path(r"C:\Users\ingri\Documents\IDsetters-HEX-Unique-ColorLibrary\IDcolorist-FINAL-Workflow-v5\06_FINAL\PNG_DETAIL_NAMED")
EMBLEM_DIR = Path(r"E:\project\my-old-site-to-make-wow-factor-new-version\aesthetic emblems")
DEST_BASE = Path(r"D:\IDsetters\LIVRO 1 - MODA EXTRAORDINÁRIA\1001 ESTÉTICAS")
STATE_FILE = Path("lote_050_542_vertexai_state.json")

# Gemini native image models via the AI Studio API-key path. Imagen
# (imagen-3.0-*, imagen-4.0-*) retired on this path and now requires Vertex
# AI with a service account — see tools/graphics/google_imagen.py, which
# routes every "gemini-*" model through generate_content the same way.
IMAGEN_MODELS = {
    "gemini-nano-banana-2.1": "Gemini Nano Banana 2.1 (recomendado, atual)",
    "gemini-3-pro-image": "Gemini 3 Pro Image",
    "gemini-3.1-flash-image": "Gemini 3.1 Flash Image",
    "gemini-2.5-flash-image": "Gemini 2.5 Flash Image (geração anterior)",
}
DEFAULT_MODEL = "gemini-nano-banana-2.1"

# Retry / rate-limit configuration (tunable via .env)
# AI Studio free tier limits vary by model — keep a conservative pace.
MAX_RETRIES = int(os.environ.get("AISTUDIO_MAX_RETRIES", "12"))
BASE_RETRY_DELAY = int(os.environ.get("AISTUDIO_BASE_RETRY_DELAY", "8"))      # seconds
MAX_RETRY_DELAY = int(os.environ.get("AISTUDIO_MAX_RETRY_DELAY", "120"))     # seconds
# Interval between consecutive image generations — conservative pacing for
# the AI Studio free tier (8s minimum; raise via env if you hit 429s less).
GENERATION_INTERVAL = float(os.environ.get("AISTUDIO_GENERATION_INTERVAL_SECONDS", "8.0"))

# Keywords that indicate DAILY quota exhaustion (not just per-minute rate limit)
DAILY_QUOTA_KEYWORDS = [
    'resource exhausted',
    'resource has been exhausted',
    'quota exceeded',
    'daily quota',
    'quota_exceeded',
    'ratequotaexceeded',
    'userratequotaexceeded',
    'daily limit exceeded',
    'quota limit exceeded',
    'dailyquotaexhausted',
    'daily quota exceeded',
    'quota has been exhausted',
]

# Per-minute rate limit keywords (429 without daily quota indicators)
RATE_LIMIT_KEYWORDS = [
    'rate limit',
    'too many requests',
    '429',
    'rate_limit_exceeded',
]


# ── Data Classes ─────────────────────────────────────────────────────────────

@dataclass
class Aesthetic:
    number: int
    name: str
    name_pt: str
    raw_block: str
    substyles: List[str] = field(default_factory=list)


@dataclass
class GenerationResult:
    aesthetic_number: int
    aesthetic_name: str
    prompt_type: str  # "IMG-INTRO" or "IMG-FINAL"
    variation: int    # 1 or 2
    success: bool
    output_path: Optional[str] = None
    error: Optional[str] = None
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    model: str = DEFAULT_MODEL
    retry_count: int = 0


@dataclass
class CheckpointState:
    completed: List[Dict] = field(default_factory=list)
    failed: List[Dict] = field(default_factory=list)
    current_index: int = 0
    last_updated: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    total_aesthetics: int = 0
    start_num: int = 0
    end_num: int = 0

    def __post_init__(self):
        if self.completed is None:
            self.completed = []
        if self.failed is None:
            self.failed = []


# ── Utility Functions ────────────────────────────────────────────────────────

def parse_taxonomy(filepath: Path, start_num: int, end_num: int) -> List[Aesthetic]:
    """Parse taxonomy file and return aesthetics in range [start_num, end_num]."""
    content = filepath.read_text(encoding="utf-8")

    # Split by "N° XXX ·" pattern
    blocks = re.split(r"\n(?=N° \d{3} ·)", content)

    aesthetics = []
    for block in blocks:
        block = block.strip()
        if not block:
            continue

        # Parse header line: N° 050 · NAME | DESC · PT: NAME_PT
        header_match = re.match(r'N° (\d{3}) · ([^|]+) \| ([^·]+) · PT: ([^\n]+)', block)
        if not header_match:
            continue

        num = int(header_match.group(1))
        if not (start_num <= num <= end_num):
            continue

        name = header_match.group(2).strip()
        desc = header_match.group(3).strip()
        name_pt = header_match.group(4).strip()

        # Extract substyles
        substyles = []
        sm = re.search(r"Substyles \(\d+\):\n((?:  .+\n?)+)", block)
        if sm:
            for linha in sm.group(1).splitlines():
                m = re.match(r"^\S+\s+(.+?)\s*\[", linha.strip())
                if m:
                    substyles.append(m.group(1).strip())

        aesthetics.append(Aesthetic(
            number=num,
            name=name,
            name_pt=name_pt,
            raw_block=block,
            substyles=substyles
        ))

    return sorted(aesthetics, key=lambda a: a.number)


def find_palette_file(aesthetic: Aesthetic) -> Optional[Path]:
    """Find palette file for aesthetic. Tries exact match first, then fuzzy."""
    num_str = f"{aesthetic.number:04d}"
    safe_name = aesthetic.name.replace("/", "-").replace("\\", "-")
    exact_filename = f"{num_str}_{safe_name}.png"
    exact_path = PALETTE_DIR / exact_filename
    if exact_path.exists():
        return exact_path

    # Fuzzy match: any file starting with the 4-digit number
    for f in PALETTE_DIR.glob(f"{num_str}_*.png"):
        return f
    return None


def find_emblem_file(aesthetic: Aesthetic) -> Optional[Path]:
    """Find emblem file for aesthetic. Tries exact match first, then fuzzy."""
    num_str = str(aesthetic.number)
    safe_name = aesthetic.name.replace("/", "-").replace("\\", "-")
    exact_filename = f"{num_str} {safe_name}.png"
    exact_path = EMBLEM_DIR / exact_filename
    if exact_path.exists():
        return exact_path

    # Fuzzy match: any file starting with "NUM "
    for f in EMBLEM_DIR.glob(f"{num_str} *.png"):
        if f.stem.startswith(f"{num_str} "):
            return f
    return None


def find_dest_folder(aesthetic: Aesthetic) -> Optional[Path]:
    """Find destination folder for aesthetic. Creates if not exists."""
    safe_name = aesthetic.name.replace("/", "-").replace("\\", "-")
    path = DEST_BASE / safe_name
    if path.exists() and path.is_dir():
        return path

    # Case-insensitive search
    for f in DEST_BASE.iterdir():
        if f.is_dir() and f.name.lower() == safe_name.lower():
            return f

    # Create if not found
    path.mkdir(parents=True, exist_ok=True)
    return path


def sanitize_filename(name: str) -> str:
    """Sanitize filename for Windows/Linux compatibility."""
    return re.sub(r'[<>:"/\\|?*]', '-', name)


def image_to_base64(path: Path) -> str:
    """Convert image file to base64 string."""
    data = base64.b64encode(path.read_bytes()).decode()
    return data


def load_state() -> CheckpointState:
    """Load checkpoint state from JSON file."""
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            return CheckpointState(**data)
        except Exception as e:
            print(f"[AVISO] Erro ao carregar state: {e}. Iniciando novo.")
    return CheckpointState()


def save_state(state: CheckpointState):
    """Save checkpoint state to JSON file atomically."""
    state.last_updated = datetime.now(timezone.utc).isoformat()
    import os
    # Atomic write: write to temp, then rename
    temp_file = STATE_FILE.with_suffix(".tmp")
    with open(temp_file, 'w', encoding='utf-8', opener=lambda p, f: os.open(p, f, 0o600)) as f:
        json.dump(asdict(state), f, indent=2, ensure_ascii=False)
    temp_file.replace(STATE_FILE)


def is_completed(state: CheckpointState, aesthetic_num: int, prompt_type: str, variation: int) -> bool:
    """Check if a specific generation was already completed successfully."""
    for item in state.completed:
        if (item.get("aesthetic_number") == aesthetic_num and
            item.get("prompt_type") == prompt_type and
            item.get("variation") == variation and
            item.get("success") is True):
            return True
    return False


def mark_completed(state: CheckpointState, result: GenerationResult):
    """Mark a generation as completed and save state."""
    state.completed.append(asdict(result))
    save_state(state)


def mark_failed(state: CheckpointState, result: GenerationResult):
    """Mark a generation as failed and save state."""
    state.failed.append(asdict(result))
    save_state(state)


def get_ai_studio_client():
    """Create google-genai client for Google AI Studio with API key auth."""
    try:
        from google import genai
    except ImportError:
        raise ImportError("google-genai não instalado. Execute: pip install google-genai")

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise AuthenticationError(
            "GEMINI_API_KEY não encontrado no .env.\n"
            "Obtenha uma chave gratuita em: https://aistudio.google.com/apikey\n"
            "Adicione ao .env: GEMINI_API_KEY=sua_chave_aqui"
        )

    print(f"[AUTH] Usando Google AI Studio com API Key")
    return genai.Client(api_key=api_key)


# ── Image Generation ──────────────────────────────────────────────────────────

async def generate_image_ai_studio(
    prompt: str,
    reference_images: List[Tuple[str, str]],  # List of (mime, base64)
    output_path: Path,
    model: str = DEFAULT_MODEL,
    max_retries: int = MAX_RETRIES,
    base_retry_delay: int = BASE_RETRY_DELAY,
    max_retry_delay: int = MAX_RETRY_DELAY
) -> Tuple[bool, Optional[str], int]:
    """
    Generate image using google-genai with Google AI Studio backend.

    Returns:
        (success, error_message, retry_count)

    Raises:
        DailyQuotaExhausted: when daily quota is exhausted (do not retry today).
        PerMinuteRateLimit: when per-minute rate limit hit (retry with backoff).
        AuthenticationError: when API key is invalid.
    """
    try:
        from google import genai
        from google.genai import types
    except ImportError:
        return False, "google-genai não instalado. Execute: pip install google-genai", 0

    # Get authenticated client
    try:
        client = get_ai_studio_client()
    except AuthenticationError as e:
        return False, str(e), 0
    except Exception as e:
        return False, f"Erro de autenticação: {e}", 0

    # Build content with reference images
    contents = [prompt]
    for mime, b64 in reference_images:
        img_bytes = base64.b64decode(b64)
        contents.append(types.Part.from_bytes(data=img_bytes, mime_type=mime))

    # Gemini image models return the image through image_config, not
    # response_modalities (that param belonged to the retired preview-era
    # multimodal models). Same contract as
    # tests/tools/test_google_imagen_gemini_backend.py in this repo.
    config = types.GenerateContentConfig(
        image_config=types.ImageConfig(aspect_ratio="1:1"),
    )

    last_error = None
    for attempt in range(max_retries):
        try:
            response = client.models.generate_content(
                model=model,
                contents=contents,
                config=config,
            )

            for part in response.candidates[0].content.parts or []:
                inline = getattr(part, "inline_data", None)
                if inline and inline.data:
                    output_path.parent.mkdir(parents=True, exist_ok=True)
                    output_path.write_bytes(inline.data)
                    return True, None, attempt

            return False, "Nenhuma imagem gerada na resposta", attempt

        except Exception as e:
            error_str = str(e)
            error_lower = error_str.lower()
            last_error = error_str

            # ── 401/403 Authentication/Permission ───────────────────────────
            if "401" in error_str or "unauthenticated" in error_lower:
                raise AuthenticationError(f"API Key inválida ou expirada: {error_str}")
            elif "403" in error_str or "permission denied" in error_lower:
                return False, f"HTTP 403 PERMISSION_DENIED: {error_str}. Verifique se a API Imagen está habilitada no projeto.", attempt

            # ── 429 / Quota handling ─────────────────────────────────────────
            is_429 = "429" in error_str
            is_rate_limit = any(kw in error_lower for kw in RATE_LIMIT_KEYWORDS)
            is_daily_quota = any(kw in error_lower for kw in DAILY_QUOTA_KEYWORDS)

            if is_429 or is_rate_limit:
                if is_daily_quota:
                    # Daily quota: retrying today is pointless
                    print(f"\n  [QUOTA DIÁRIA ESGOTADA] Quota diária do AI Studio foi consumida.")
                    print(f"  [QUOTA DIÁRIA ESGOTADA] Retries não vão funcionar — aguarde até meia-noite UTC (21h Brasília).")
                    raise DailyQuotaExhausted(f"Daily quota exhausted: {error_str[:200]}")

                # Per-minute rate limit — retry with exponential backoff + jitter
                wait = min(base_retry_delay * (2 ** attempt) + random.uniform(0, 5), max_retry_delay)
                print(f"  [RETRY] Rate limit por minuto (429), aguardando {int(wait)}s... (tentativa {attempt + 1}/{max_retries})")
                await asyncio.sleep(wait)
                continue

            # ── 5xx / Server errors ──────────────────────────────────────────
            elif "500" in error_str or "503" in error_str or "unavailable" in error_lower:
                wait = min(base_retry_delay * (attempt + 1) + random.uniform(0, 3), max_retry_delay)
                print(f"  [RETRY] Erro de servidor (5xx), aguardando {int(wait)}s... (tentativa {attempt + 1}/{max_retries})")
                await asyncio.sleep(wait)
                continue

            # ── Network timeout ──────────────────────────────────────────────
            elif "10060" in error_str or "WinError 10060" in error_str or "timeout" in error_lower or "timed out" in error_lower:
                wait = min(base_retry_delay * (attempt + 1) + random.uniform(0, 3), max_retry_delay)
                print(f"  [RETRY] Timeout de rede, aguardando {int(wait)}s... (tentativa {attempt + 1}/{max_retries})")
                await asyncio.sleep(wait)
                continue

            # ── Other errors - retry if not last attempt ─────────────────────
            elif attempt < max_retries - 1:
                wait = min(base_retry_delay * (attempt + 1), max_retry_delay)
                print(f"  [RETRY] Erro: {error_str[:150]}, aguardando {int(wait)}s... (tentativa {attempt + 1}/{max_retries})")
                await asyncio.sleep(wait)
                continue

            return False, f"Erro após {max_retries} tentativas: {last_error}", attempt

    return False, f"Max retries exceeded: {last_error}", max_retries - 1


# ── Prompts ───────────────────────────────────────────────────────────────────

PROMPT_IMG_INTRO = """[{name}] aesthetic text in diegetic style: [{name}]. Fashion and fine-art poster photograph in which this visual world is immediately recognizable through its most defining silhouettes, materials, surfaces, objects, environment, cultural codes, spatial logic, atmosphere, and image-making language. Do not rely on mood alone. Make the identity physically present and visually unmistakable. Create one iconic, poster-worthy image built around a strong visual idea. Fashion remains the primary visual event, but figure, garment, styling, grooming, posture, gesture, materials, surroundings, and atmosphere must all belong to the same coherent world. Every important visible element should reinforce its specific visual identity. The sole textual element in the entire image must reproduce the exact opening aesthetic name from this prompt, once only. Integrate it physically into the scene as something native to this world, never as flat typography, digital lettering, caption, or graphic overlay. Let the world itself determine how the title exists materially — through its own objects, surfaces, structures, garments, light, shadow, reflections, environmental traces, or other native physical means. The title should be clearly readable yet secondary to the image, discovered within the scene rather than placed over it. Let this visual language determine setting, scale, composition, camera position, lens behavior, depth, exposure, motion, grain, tonal character, print texture, and believable source and quality of light. Avoid generic fashion posters, generic luxury imagery, standard editorial poses, arbitrary surrealism, and visual solutions that could belong equally to many other aesthetics. Use the attached color palette as the native chromatic language of the image. Let its colors appear with whatever hierarchy, contrast, density, repetition, or restraint best expresses this world, without imposing a fixed number of colors or flattening the palette. The result must feel like a collectible art-book poster: bold, immersive, visually specific, materially convincing, and impossible to confuse with a neighboring visual world. No additional text, letters, numbers, logos, branding, signatures, captions, watermark, borders, interface elements, or graphic overlay."""


PROMPT_IMG_FINAL = """[{name}] aesthetic outdoors past in the left and future in the right (the future side). Full body figure. Walking for the future. Create the definitive last-view image of this aesthetic as a magnetic, unforgettable fine-art fashion photograph. Make the aesthetic unmistakably visible through its most defining forms, silhouettes, materials, surfaces, motifs, objects, environment, cultural codes, atmosphere, and image-making language. Build the composition as a seamless left-to-right visual evolution. The left side carries the inherited, historical, remembered, established, or fading state of this visual world. The right side reveals what this same world is becoming: transformed, emerging, intensified, hybridized, refined, destabilized, or renewed according to its own internal logic. Do not create a literal timeline, diagram, split screen, or before-and-after. The transition must be felt naturally through the image itself. Place one dominant fashion figure in motion from left toward right, physically crossing this transformation. The figure acts as the living bridge between memory and becoming. Let garment, silhouette, styling, grooming, posture, movement, and material behavior evolve naturally across the passage while remaining unmistakably part of the same aesthetic family. Make both sides rich in concrete aesthetic evidence. Let the transformation emerge through whatever belongs most naturally to this world: material, silhouette, architecture, objects, spatial organization, texture, technology, atmosphere, light, scale, density, or cultural signals. Preserve continuity across the frame so the image feels like one world changing state, never a collage of two unrelated scenes. Fashion remains the primary visual event, but every surrounding element must intensify the aesthetic rather than decorate it. Avoid generic editorial fashion, generic luxury imagery, arbitrary surrealism, vague futurism, empty symbolism, and visual choices that could belong equally well to many neighboring aesthetics. Use the attached color palette as the native chromatic language of the scene. Let its colors appear with natural hierarchy, contrast, repetition, transition, and emphasis according to the aesthetic itself. Avoid unrelated off-palette contamination. Let the aesthetic determine the environment, camera distance, framing, perspective, lens behavior, depth, motion, exposure, grain, tonal character, print texture, and believable source and quality of light. The result must feel like the final visual sentence of the chapter: immediate, seductive, richly specific, and impossible to confuse with another aesthetic. Create exceptional afterimage power — the image the viewer still sees after closing the book. Full-page collectible art-book quality. No text, letters, numbers, logos, branding, signatures, captions, watermark, borders, interface elements, or graphic overlay."""


# ── Aesthetic Processing ──────────────────────────────────────────────────────

async def process_aesthetic(
    aesthetic: Aesthetic,
    state: CheckpointState,
    final_slot_num: int,
    model: str = DEFAULT_MODEL,
    generation_interval: float = GENERATION_INTERVAL,
    max_retries: int = MAX_RETRIES,
    base_retry_delay: int = BASE_RETRY_DELAY,
    max_retry_delay: int = MAX_RETRY_DELAY
) -> List[GenerationResult]:
    results = []

    palette_path = find_palette_file(aesthetic)
    emblem_path = find_emblem_file(aesthetic)
    dest_folder = find_dest_folder(aesthetic)

    if not palette_path:
        print(f"  [AVISO] Paleta de cores não encontrada para {aesthetic.number:03d} {aesthetic.name}")
        return results
    if not emblem_path:
        print(f"  [AVISO] Emblema não encontrado para {aesthetic.number:03d} {aesthetic.name}")
        return results
    if not dest_folder:
        print(f"  [AVISO] Pasta de destino não encontrada para {aesthetic.number:03d} {aesthetic.name}")
        return results

    print(f"  Paleta: {palette_path.name}")
    print(f"  Emblema: {emblem_path.name}")
    print(f"  Destino: {dest_folder.name}")

    safe_name = sanitize_filename(aesthetic.name)

    reference_images = []
    reference_images.append(("image/png", image_to_base64(palette_path)))
    reference_images.append(("image/png", image_to_base64(emblem_path)))

    # Prompt 1: IMG-INTRO (2 variations)
    for variation in [1, 2]:
        if is_completed(state, aesthetic.number, "IMG-INTRO", variation):
            print(f"  [OK] IMG-INTRO_v{variation} já concluído")
            continue

        output_name = f"{safe_name} 0 IMG-INTRO_v{variation}.png"
        output_path = dest_folder / output_name

        print(f"  Gerando IMG-INTRO_v{variation}...")
        prompt = PROMPT_IMG_INTRO.replace("[{name}]", aesthetic.name)

        success, error, retry_count = await generate_image_ai_studio(
            prompt, reference_images, output_path, model,
            max_retries=max_retries,
            base_retry_delay=base_retry_delay,
            max_retry_delay=max_retry_delay
        )

        result = GenerationResult(
            aesthetic_number=aesthetic.number,
            aesthetic_name=aesthetic.name,
            prompt_type="IMG-INTRO",
            variation=variation,
            success=success,
            output_path=str(output_path) if success else None,
            error=error,
            model=model,
            retry_count=retry_count
        )

        if success:
            print(f"  [OK] Salvo: {output_name}")
            mark_completed(state, result)
        else:
            print(f"  [FALHA] Falhou: {error}")
            mark_failed(state, result)

        results.append(result)

        # Respect rate limit between generations
        if variation < 2:  # Don't sleep after last variation
            await asyncio.sleep(generation_interval)

    # Prompt 2: IMG-FINAL (2 variations)
    for variation in [1, 2]:
        if is_completed(state, aesthetic.number, "IMG-FINAL", variation):
            print(f"  [OK] IMG-FINAL_v{variation} já concluído")
            continue

        output_name = f"{safe_name} {final_slot_num} IMG-FINAL_v{variation}.png"
        output_path = dest_folder / output_name

        print(f"  Gerando IMG-FINAL_v{variation}...")
        prompt = PROMPT_IMG_FINAL.replace("[{name}]", aesthetic.name)

        success, error, retry_count = await generate_image_ai_studio(
            prompt, reference_images, output_path, model,
            max_retries=max_retries,
            base_retry_delay=base_retry_delay,
            max_retry_delay=max_retry_delay
        )

        result = GenerationResult(
            aesthetic_number=aesthetic.number,
            aesthetic_name=aesthetic.name,
            prompt_type="IMG-FINAL",
            variation=variation,
            success=success,
            output_path=str(output_path) if success else None,
            error=error,
            model=model,
            retry_count=retry_count
        )

        if success:
            print(f"  [OK] Salvo: {output_name}")
            mark_completed(state, result)
        else:
            print(f"  [FALHA] Falhou: {error}")
            mark_failed(state, result)

        results.append(result)

        # Respect rate limit between generations
        if variation < 2:  # Don't sleep after last variation
            await asyncio.sleep(generation_interval)

    return results


# ── Batch Runner ──────────────────────────────────────────────────────────────

async def run_batch(
    start_num: int,
    end_num: int,
    test_one: Optional[int] = None,
    final_slot: int = 99,
    model: str = DEFAULT_MODEL,
    generation_interval: float = GENERATION_INTERVAL,
    max_retries: int = MAX_RETRIES,
    base_retry_delay: int = BASE_RETRY_DELAY,
    max_retry_delay: int = MAX_RETRY_DELAY
):
    # Verify config
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("[ERRO] GEMINI_API_KEY não encontrado no .env")
        print("       Obtenha uma chave gratuita em: https://aistudio.google.com/apikey")
        sys.exit(1)

    print(f"[OK] Google AI Studio: model={model}")
    print(f"[OK] Config de retry: max_retries={max_retries}, base_delay={base_retry_delay}s, max_delay={max_retry_delay}s")
    print(f"[OK] Intervalo entre gerações: {generation_interval}s (respeita ~10 RPM free tier)")
    print("[INFO] Autenticação: GEMINI_API_KEY (AI Studio free tier)")

    state = load_state()
    print(f"[OK] State carregado: {len(state.completed)} concluídos, {len(state.failed)} falharam")

    if test_one:
        aesthetics = parse_taxonomy(TAXONOMY_FILE, test_one, test_one)
        if not aesthetics:
            print(f"[ERRO] Estética {test_one} não encontrada na taxonomia")
            sys.exit(1)
        print(f"[TESTE] Modo teste: processando apenas {aesthetics[0].number:03d} {aesthetics[0].name}")
    else:
        aesthetics = parse_taxonomy(TAXONOMY_FILE, start_num, end_num)
        print(f"[LOTE] Modo lote: processando {len(aesthetics)} estéticas ({start_num:03d}-{end_num:03d})")

    if not aesthetics:
        print("[ERRO] Nenhuma estética encontrada no intervalo")
        sys.exit(1)

    # Update state metadata
    state.total_aesthetics = len(aesthetics)
    state.start_num = aesthetics[0].number
    state.end_num = aesthetics[-1].number
    save_state(state)

    for idx, aesthetic in enumerate(aesthetics):
        # Calculate final slot number based on substyle count
        substyles = aesthetic.substyles
        final_slot_num = 8 + len(substyles) if final_slot == 99 else final_slot

        print(f"\n{'='*60}")
        print(f"Processando {aesthetic.number:03d} · {aesthetic.name} (subestilos: {len(substyles)}, FINAL slot: {final_slot_num})")
        print(f"{'='*60}")

        try:
            await process_aesthetic(
                aesthetic, state, final_slot_num, model,
                generation_interval=generation_interval,
                max_retries=max_retries,
                base_retry_delay=base_retry_delay,
                max_retry_delay=max_retry_delay
            )
        except DailyQuotaExhausted:
            print(f"\n{'='*60}")
            print("[QUOTA DIÁRIA ESGOTADA] Encerrando processamento.")
            print(f"   Progresso salvo em: {STATE_FILE}")
            print(f"   Completados até agora: {len(state.completed)}")
            print(f"   Falhas até agora: {len(state.failed)}")
            print(f"   Retome amanhã com:  python gerar_lote_vertexai.py --resume")
            print(f"   (a quota reinicia à meia-noite UTC = 21h horário de Brasília)")
            print(f"{'='*60}")
            sys.exit(0)
        except AuthenticationError as e:
            print(f"\n[ERRO CRÍTICO] Falha de autenticação: {e}")
            print(f"   Verifique sua GEMINI_API_KEY no .env")
            sys.exit(1)

        # Update progress index
        state.current_index = idx + 1
        save_state(state)

        # Small delay between aesthetics to be extra safe
        if idx < len(aesthetics) - 1:
            await asyncio.sleep(2)

    print(f"\n{'='*60}")
    print("[CONCLUÍDO] Lote completo!")
    print(f"   Concluídos com sucesso: {len(state.completed)}")
    print(f"   Falharam: {len(state.failed)}")
    print(f"   State salvo em: {STATE_FILE}")
    print(f"{'='*60}")

    # Print summary of failures if any
    if state.failed:
        print("\n[RESUMO DE FALHAS]")
        for fail in state.failed:
            print(f"  - {fail['aesthetic_number']:03d} {fail['aesthetic_name']} | {fail['prompt_type']}_v{fail['variation']}: {fail['error'][:100]}")


# ── Entry Point ────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Batch generate images for 1001 Aesthetics using Google AI Studio (Imagen 3)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Exemplos:
  python gerar_lote_vertexai.py --test-one 050
  python gerar_lote_vertexai.py --start 50 --end 542
  python gerar_lote_vertexai.py --resume
  python gerar_lote_vertexai.py --resume --start 50 --end 542

Variaveis de ambiente (.env):
  GEMINI_API_KEY            Chave do AI Studio (obrigatoria)
  AISTUDIO_MAX_RETRIES      Max tentativas por imagem (padrao: 12)
  AISTUDIO_BASE_RETRY_DELAY Delay base em segundos (padrao: 8)
  AISTUDIO_MAX_RETRY_DELAY  Delay maximo em segundos (padrao: 120)
  AISTUDIO_GENERATION_INTERVAL_SECONDS  Intervalo entre geracoes (padrao: 8.0)

Quotas AI Studio Free Tier:
  Limites variam por modelo Gemini -> mantenha ritmo conservador (padrao 8s/requisicao)
  Rate limit (429/min) -> backoff exponencial + retry
  Quota diaria esgotada -> para, retoma amanha (meia-noite UTC)
        """
    )
    parser.add_argument("--test-one", type=int, help="Testar com uma única estética (ex: 050)")
    parser.add_argument("--start", type=int, default=50, help="Número inicial da estética (padrão: 50)")
    parser.add_argument("--end", type=int, default=542, help="Número final da estética (padrão: 542)")
    parser.add_argument("--final-slot", type=int, default=99, help="Número do slot FINAL no nome do arquivo (padrão: auto baseado em subestilos)")
    parser.add_argument("--model", type=str, default=DEFAULT_MODEL, choices=list(IMAGEN_MODELS.keys()), help=f"Modelo Gemini de imagem (padrão: {DEFAULT_MODEL})")
    parser.add_argument("--resume", action="store_true", help="Retomar do checkpoint salvo")
    parser.add_argument("--interval", type=float, default=GENERATION_INTERVAL, help=f"Segundos entre gerações (padrão: {GENERATION_INTERVAL})")
    parser.add_argument("--max-retries", type=int, default=MAX_RETRIES, help=f"Max tentativas por imagem (padrão: {MAX_RETRIES})")
    parser.add_argument("--base-delay", type=int, default=BASE_RETRY_DELAY, help=f"Delay base retry em segundos (padrão: {BASE_RETRY_DELAY})")
    parser.add_argument("--max-delay", type=int, default=MAX_RETRY_DELAY, help=f"Delay máximo retry em segundos (padrão: {MAX_RETRY_DELAY})")
    args = parser.parse_args()

    # Validate paths exist
    for path, name in [(TAXONOMY_FILE, "Taxonomia"), (PALETTE_DIR, "Paletas"), (EMBLEM_DIR, "Emblemas"), (DEST_BASE, "Destino")]:
        if not path.exists():
            print(f"[AVISO] Caminho não encontrado: {name} = {path}")

    if args.resume:
        asyncio.run(run_batch(
            args.start, args.end,
            final_slot=args.final_slot,
            model=args.model,
            generation_interval=args.interval,
            max_retries=args.max_retries,
            base_retry_delay=args.base_delay,
            max_retry_delay=args.max_delay
        ))
    elif args.test_one:
        asyncio.run(run_batch(
            args.test_one, args.test_one,
            test_one=args.test_one,
            final_slot=args.final_slot,
            model=args.model,
            generation_interval=args.interval,
            max_retries=args.max_retries,
            base_retry_delay=args.base_delay,
            max_retry_delay=args.max_delay
        ))
    else:
        asyncio.run(run_batch(
            args.start, args.end,
            final_slot=args.final_slot,
            model=args.model,
            generation_interval=args.interval,
            max_retries=args.max_retries,
            base_retry_delay=args.base_delay,
            max_retry_delay=args.max_delay
        ))


if __name__ == "__main__":
    main()