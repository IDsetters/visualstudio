#!/usr/bin/env python3
"""
Midjourney automation for 1001 Aesthetics encyclopedia.
Generates 2 images per aesthetic starting from #50 using the official web UI.

Usage:
    python -m generators.midjourney_1001_aesthetics --start-from 50
    python -m generators.midjourney_1001_aesthetics --start-from 50 --max-aesthetics 10 --dry-run
    python -m generators.midjourney_1001_aesthetics --resume
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from dataclasses import dataclass, asdict, field
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from PIL import Image, UnidentifiedImageError

try:
    from playwright.async_api import async_playwright
except ImportError:
    print("Playwright not installed. Run: pip install playwright && playwright install chromium")
    sys.exit(1)

try:
    from lib.env_loader import load_env
except ImportError:
    def load_env():
        pass

REPO_ROOT = Path(__file__).resolve().parents[1]
TAXONOMY_FILE = REPO_ROOT.parent / "1001aesthetics_taxonomy.txt"
DEFAULT_PROFILE_DIR = REPO_ROOT / "browser_profiles" / "midjourney"
DEFAULT_OUTPUT_DIR = REPO_ROOT / "output" / "midjourney_1001"
STATE_FILE = REPO_ROOT / "midjourney_1001_state.json"

MIDJOURNEY_HOSTS = {"midjourney.com", "www.midjourney.com"}


@dataclass
class Aesthetic:
    number: int
    name_en: str
    name_pt: str
    category: str
    locus: str
    archetype: str
    personas: list[str]
    substyles: list[dict]
    palette: list[str]
    notion_url: str
    raw_text: str


@dataclass
class GenerationResult:
    aesthetic_number: int
    aesthetic_name: str
    prompt_index: int  # 1 or 2
    prompt: str
    image_path: Optional[str] = None
    success: bool = False
    error: Optional[str] = None
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())


@dataclass
class RunState:
    current_aesthetic: int = 50
    completed: list[GenerationResult] = field(default_factory=list)
    failed: list[GenerationResult] = field(default_factory=list)
    started_at: str = field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat())

    def save(self, path: Path):
        self.updated_at = datetime.now().isoformat()
        data = {
            "current_aesthetic": self.current_aesthetic,
            "completed": [asdict(r) for r in self.completed],
            "failed": [asdict(r) for r in self.failed],
            "started_at": self.started_at,
            "updated_at": self.updated_at,
        }
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False))

    @classmethod
    def load(cls, path: Path) -> "RunState":
        if not path.exists():
            return cls()
        data = json.loads(path.read_text(encoding="utf-8"))
        state = cls(
            current_aesthetic=data.get("current_aesthetic", 50),
            completed=[GenerationResult(**r) for r in data.get("completed", [])],
            failed=[GenerationResult(**r) for r in data.get("failed", [])],
            started_at=data.get("started_at", datetime.now().isoformat()),
            updated_at=data.get("updated_at", datetime.now().isoformat()),
        )
        return state


def _official_url(name: str, value: str) -> str:
    parsed = urlsplit(value)
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if parsed.username or parsed.password:
        raise ValueError(f"{name} must not include embedded credentials")
    if (
        parsed.scheme != "https"
        or not any(
            hostname == domain or hostname.endswith(f".{domain}")
            for domain in MIDJOURNEY_HOSTS
        )
    ):
        raise ValueError(f"{name} must use an HTTPS Midjourney website URL")
    return value


def _required_setting(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Set {name} before using Midjourney web automation")
    return value


def _profile_dir() -> Path:
    value = os.environ.get("MIDJOURNEY_USER_DATA_DIR", "").strip()
    return Path(value).expanduser() if value else DEFAULT_PROFILE_DIR


def _timeout_ms() -> int:
    try:
        timeout_seconds = int(os.environ.get("MIDJOURNEY_GENERATION_TIMEOUT_SECONDS", "600"))
    except ValueError as exc:
        raise ValueError("MIDJOURNEY_GENERATION_TIMEOUT_SECONDS must be an integer") from exc
    if timeout_seconds <= 0:
        raise ValueError("MIDJOURNEY_GENERATION_TIMEOUT_SECONDS must be positive")
    return timeout_seconds * 1000


def _headless() -> bool:
    value = os.environ.get("MIDJOURNEY_HEADLESS", "false").strip().lower()
    if value not in {"true", "false"}:
        raise ValueError("MIDJOURNEY_HEADLESS must be true or false")
    return value == "true"


def _validate_image(path: Path) -> None:
    try:
        with Image.open(path) as image:
            image.verify()
    except (OSError, UnidentifiedImageError) as exc:
        raise RuntimeError(f"Midjourney download is not a valid image: {path}") from exc


def parse_taxonomy(filepath: Path) -> list[Aesthetic]:
    """Parse the 1001 Aesthetics taxonomy file."""
    content = filepath.read_text(encoding="utf-8")
    aesthetics = []

    # Split by "N° " pattern
    pattern = r"N°\s+(\d+)\s*[·•]\s*([^|]+)\s*\|\s*([^·\n]+)"
    matches = list(re.finditer(pattern, content))

    for i, match in enumerate(matches):
        number = int(match.group(1))
        name_en = match.group(2).strip()
        name_pt = match.group(3).strip()

        # Find the end of this entry (start of next or end of file)
        start = match.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(content)
        entry_text = content[start:end]

        # Parse category line
        category_match = re.search(r"[🤔💡🚀🤖🏺🤝🌱♻️🕯️🎶]+\s*([^·\n]+)", entry_text)
        category = category_match.group(1).strip() if category_match else ""

        # Parse locus line
        locus_match = re.search(r"📍\s*([^·\n]+)", entry_text)
        locus = locus_match.group(1).strip() if locus_match else ""

        # Parse archetype
        archetype_match = re.search(r"🃏\s*Archetype:\s*([^\n]+)", entry_text)
        archetype = archetype_match.group(1).strip() if archetype_match else ""

        # Parse personas
        personas = []
        personas_match = re.search(r"🎪\s*Personas:\s*([^\n]+)", entry_text)
        if personas_match:
            personas_text = personas_match.group(1)
            # Split by · but keep emoji+text together
            persona_parts = re.split(r"\s*[·•]\s*", personas_text)
            personas = [p.strip() for p in persona_parts if p.strip()]

        # Parse substyles (simplified - just count them)
        substyles = []
        substyles_section = re.search(r"🖌️\s*Substyles\s*\((\d+)\):([^🎨]+)", entry_text, re.DOTALL)
        if substyles_section:
            substyles_text = substyles_section.group(2)
            # Simple extraction: lines starting with emoji
            lines = substyles_text.strip().split('\n')
            for line in lines:
                line = line.strip()
                if line and line[0] in '🔸💻🕉️🌌🧬🌊⚡✨🌑🔦🎨🔢🔗🔺🌐📏🏗🌀🌿⭐🛡️🥁🐝❄️💫🕰️⚖️🏛️🔱🎭🧠🌱🔄🔺👐🧬🏗️🌍🎼💻⚖️🔢⚡🌟🔍🎵📊🌀💻🔄🎨🌊🌈🔧⬜🌿✂️💥🎭🏛️👑🌟⚔️🕯️💫🏔️🎿🪵🏠🧗🐄❄️🛶🌺🔮♻️🏙️💻⚫✨🎨🌱⚖️👔🔥✨⚪🎭💻📷🎬📖🎵💾🌾🏙️📺🌸🖤🤖✨☕💃🐎🥩⚽🌅🧉👾🌈🤖🌸💜🎮🕳️':
                    # Extract name between emoji and [
                    match = re.match(r"^(.+?)\s*\[(.+)\]$", line)
                    if match:
                        substyles.append({
                            "emoji": line[0],
                            "name": match.group(1).strip(),
                            "description": match.group(2).strip()
                        })

        # Parse palette - find the LAST 🎨 which is the color palette
        palette = []
        palette_matches = list(re.finditer(r"🎨\s*([^\n]+)", entry_text))
        if palette_matches:
            # Use the last match (the actual color palette at the end)
            palette_text = palette_matches[-1].group(1)
            # Extract hex codes
            hex_codes = re.findall(r"#[0-9A-Fa-f]{6}", palette_text)
            palette = hex_codes

        # Parse Notion URL
        notion_match = re.search(r"(https://app\.notion\.com/p/[a-z0-9]+)", entry_text)
        notion_url = notion_match.group(1) if notion_match else ""

        aesthetic = Aesthetic(
            number=number,
            name_en=name_en,
            name_pt=name_pt,
            category=category,
            locus=locus,
            archetype=archetype,
            personas=personas,
            substyles=substyles,
            palette=palette,
            notion_url=notion_url,
            raw_text=entry_text.strip(),
        )
        aesthetics.append(aesthetic)

    return aesthetics


def build_prompt_1(aesthetic: Aesthetic) -> str:
    """Build the first prompt: diegetic text poster."""
    palette_str = ", ".join(aesthetic.palette)
    name = aesthetic.name_en.split(" | ")[0].strip()

    prompt = (
        f"{name} aesthetic text in diegetic style: {name}. "
        f"Fashion and fine-art poster photograph in which this visual world is immediately recognizable "
        f"through its most defining silhouettes, materials, surfaces, objects, environment, cultural codes, "
        f"spatial logic, atmosphere, and image-making language. Do not rely on mood alone. "
        f"Make the identity physically present and visually unmistakable. "
        f"Create one iconic, poster-worthy image built around a strong visual idea. "
        f"Fashion remains the primary visual event, but figure, garment, styling, grooming, posture, "
        f"gesture, materials, surroundings, and atmosphere must all belong to the same coherent world. "
        f"Every important visible element should reinforce its specific visual identity. "
        f"The sole textual element in the entire image must reproduce the exact opening aesthetic name "
        f"from this prompt, once only. Integrate it physically into the scene as something native to this world, "
        f"never as flat typography, digital lettering, caption, or graphic overlay. "
        f"Let the world itself determine how the title exists materially — through its own objects, surfaces, "
        f"structures, garments, light, shadow, reflections, environmental traces, or other native physical means. "
        f"The title should be clearly readable yet secondary to the image, discovered within the scene rather "
        f"than placed over it. Let this visual language determine setting, scale, composition, camera position, "
        f"lens behavior, depth, exposure, motion, grain, tonal character, print texture, and believable source "
        f"and quality of light. Avoid generic fashion posters, generic luxury imagery, standard editorial poses, "
        f"arbitrary surrealism, and visual solutions that could belong equally to many other aesthetics. "
        f"Use the attached color palette as the native chromatic language of the image. "
        f"Let its colors appear with whatever hierarchy, contrast, density, repetition, or restraint best "
        f"expresses this world, without imposing a fixed number of colors or flattening the palette. "
        f"The result must feel like a collectible art-book poster: bold, immersive, visually specific, "
        f"materially convincing, and impossible to confuse with a neighboring visual world. "
        f"No additional text, letters, numbers, logos, branding, signatures, captions, watermark, borders, "
        f"interface elements, or graphic overlay. "
        f"Color palette: {palette_str}"
    )
    return prompt


def build_prompt_2(aesthetic: Aesthetic) -> str:
    """Build the second prompt: past-to-future evolution."""
    palette_str = ", ".join(aesthetic.palette)
    name = aesthetic.name_en.split(" | ")[0].strip()

    prompt = (
        f"{name} aesthetic outdoors past in the left and future in the right (the future side). "
        f"Full body figure. Walking for the future. Create the definitive last-view image of this aesthetic "
        f"as a magnetic, unforgettable fine-art fashion photograph. Make the aesthetic unmistakably visible "
        f"through its most defining forms, silhouettes, materials, surfaces, motifs, objects, environment, "
        f"cultural codes, atmosphere, and image-making language. Build the composition as a seamless "
        f"left-to-right visual evolution. The left side carries the inherited, historical, remembered, "
        f"established, or fading state of this visual world. The right side reveals what this same world "
        f"is becoming: transformed, emerging, intensified, hybridized, refined, destabilized, or renewed "
        f"according to its own internal logic. Do not create a literal timeline, diagram, split screen, or "
        f"before-and-after. The transition must be felt naturally through the image itself. Place one "
        f"dominant fashion figure in motion from left toward right, physically crossing this transformation. "
        f"The figure acts as the living bridge between memory and becoming. Let garment, silhouette, "
        f"styling, grooming, posture, movement, and material behavior evolve naturally across the passage "
        f"while remaining unmistakably part of the same aesthetic family. Make both sides rich in concrete "
        f"aesthetic evidence. Let the transformation emerge through whatever belongs most naturally to this "
        f"world: material, silhouette, architecture, objects, spatial organization, texture, technology, "
        f"atmosphere, light, scale, density, or cultural signals. Preserve continuity across the frame so "
        f"the image feels like one world changing state, never a collage of two unrelated scenes. Fashion "
        f"remains the primary visual event, but every surrounding element must intensify the aesthetic rather "
        f"than decorate it. Avoid generic editorial fashion, generic luxury, arbitrary surrealism, vague "
        f"futurism, empty symbolism, and visual choices that could belong equally well to many neighboring "
        f"aesthetics. Use the attached color palette as the native chromatic language of the scene. "
        f"Let its colors appear with natural hierarchy, contrast, repetition, transition, and emphasis "
        f"according to the aesthetic itself. Avoid unrelated off-palette contamination. Let the aesthetic "
        f"determine the environment, camera distance, framing, perspective, lens behavior, depth, motion, "
        f"exposure, grain, tonal character, print texture, and believable source and quality of light. "
        f"The result must feel like the final visual sentence of the chapter: immediate, seductive, richly "
        f"specific, and impossible to confuse with another aesthetic. Create exceptional afterimage power — "
        f"the image the viewer still sees after closing the book. Full-page collectible art-book quality. "
        f"No text, letters, numbers, logos, branding, signatures, captions, watermark, borders, interface "
        f"elements, or graphic overlay. "
        f"Color palette: {palette_str}"
    )
    return prompt


async def connect_to_chrome_cdp(port: int = 9222):
    """Try to connect to existing Chrome via CDP."""
    from playwright.async_api import async_playwright

    playwright = await async_playwright().start()
    try:
        browser = await playwright.chromium.connect_over_cdp(f"http://localhost:{port}")
        return playwright, browser
    except Exception as e:
        await playwright.stop()
        raise RuntimeError(f"Could not connect to Chrome on port {port}: {e}")


async def generate_image(
    prompt: str,
    destination: Path,
    profile_dir: Path,
    headless: bool,
    timeout_ms: int,
    use_cdp: bool = False,
    cdp_port: int = 9222,
) -> Path:
    """Submit one prompt in Midjourney web UI and save the download."""
    url = _official_url(
        "MIDJOURNEY_GENERATOR_URL",
        os.environ.get("MIDJOURNEY_GENERATOR_URL", "https://www.midjourney.com/imagine").strip()
        or "https://www.midjourney.com/imagine",
    )
    prompt_selector = _required_setting("MIDJOURNEY_PROMPT_SELECTOR")
    generate_selector = _required_setting("MIDJOURNEY_GENERATE_SELECTOR")
    download_selector = _required_setting("MIDJOURNEY_DOWNLOAD_SELECTOR")
    reference_selector = os.environ.get("MIDJOURNEY_REFERENCE_UPLOAD_SELECTOR", "").strip()
    upscale_selector = os.environ.get("MIDJOURNEY_UPSCALE_SELECTOR", "").strip()

    destination.parent.mkdir(parents=True, exist_ok=True)

    playwright = None
    browser = None
    context = None

    try:
        if use_cdp:
            playwright, browser = await connect_to_chrome_cdp(cdp_port)
            context = browser.contexts[0] if browser.contexts else await browser.new_context()
        else:
            playwright = await async_playwright().start()
            profile_dir.mkdir(parents=True, exist_ok=True)
            context = await playwright.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                headless=headless,
                accept_downloads=True,
            )

        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)

        # Fill prompt
        await page.locator(prompt_selector).fill(prompt, timeout=timeout_ms)

        # Click generate
        await page.locator(generate_selector).click(timeout=timeout_ms)

        # Click upscale if selector configured
        if upscale_selector:
            try:
                await page.locator(upscale_selector).click(timeout=timeout_ms)
            except Exception:
                pass  # Upscale optional

        # Wait for download
        async with page.expect_download(timeout=timeout_ms) as download_info:
            await page.locator(download_selector).click(timeout=timeout_ms)
        download = await download_info.value
        await download.save_as(str(destination))

        # Validate
        await asyncio.to_thread(_validate_image, destination)

        return destination

    finally:
        if context and not use_cdp:
            await context.close()
        if browser and use_cdp:
            await browser.close()
        if playwright:
            await playwright.stop()


async def run_generation(
    aesthetics: list[Aesthetic],
    start_from: int,
    max_aesthetics: Optional[int],
    output_dir: Path,
    profile_dir: Path,
    headless: bool,
    timeout_ms: int,
    use_cdp: bool,
    cdp_port: int,
    dry_run: bool,
    state: RunState,
) -> RunState:
    """Run the generation loop."""
    # Filter aesthetics
    filtered = [a for a in aesthetics if a.number >= start_from]
    if max_aesthetics:
        filtered = filtered[:max_aesthetics]

    print(f"Processing {len(filtered)} aesthetics starting from #{start_from}")

    for aesthetic in filtered:
        state.current_aesthetic = aesthetic.number
        print(f"\n{'='*60}")
        print(f"Processing #{aesthetic.number:03d}: {aesthetic.name_en}")
        print(f"{'='*60}")

        # Build prompts
        prompts = [
            ("prompt_1_diegetic_poster", build_prompt_1(aesthetic)),
            ("prompt_2_past_future", build_prompt_2(aesthetic)),
        ]

        for prompt_idx, (prompt_name, prompt) in enumerate(prompts, 1):
            # Check if already completed
            existing = next(
                (r for r in state.completed
                 if r.aesthetic_number == aesthetic.number and r.prompt_index == prompt_idx),
                None
            )
            if existing and existing.success:
                print(f"  Prompt {prompt_idx} already completed, skipping")
                continue

            # Prepare output path
            safe_name = re.sub(r'[^\w\s-]', '', aesthetic.name_en).strip().replace(' ', '_')
            safe_name = safe_name[:80]
            aesthetic_dir = output_dir / f"N{chr(176)}_{aesthetic.number:03d}_{safe_name}"
            aesthetic_dir.mkdir(parents=True, exist_ok=True)

            image_path = aesthetic_dir / f"{prompt_name}.png"
            metadata_path = aesthetic_dir / f"{prompt_name}_metadata.json"

            if dry_run:
                print(f"  [DRY RUN] Prompt {prompt_idx}: {prompt[:100]}...")
                print(f"  [DRY RUN] Would save to: {image_path}")
                result = GenerationResult(
                    aesthetic_number=aesthetic.number,
                    aesthetic_name=aesthetic.name_en,
                    prompt_index=prompt_idx,
                    prompt=prompt,
                    image_path=str(image_path),
                    success=True,
                )
                state.completed.append(result)
                continue

            print(f"  Generating prompt {prompt_idx}/2...")
            try:
                await generate_image(
                    prompt=prompt,
                    destination=image_path,
                    profile_dir=profile_dir,
                    headless=headless,
                    timeout_ms=timeout_ms,
                    use_cdp=use_cdp,
                    cdp_port=cdp_port,
                )

                # Save metadata
                metadata = {
                    "aesthetic_number": aesthetic.number,
                    "aesthetic_name_en": aesthetic.name_en,
                    "aesthetic_name_pt": aesthetic.name_pt,
                    "category": aesthetic.category,
                    "locus": aesthetic.locus,
                    "archetype": aesthetic.archetype,
                    "palette": aesthetic.palette,
                    "notion_url": aesthetic.notion_url,
                    "prompt_index": prompt_idx,
                    "prompt_name": prompt_name,
                    "prompt": prompt,
                    "image_path": str(image_path),
                    "generated_at": datetime.now().isoformat(),
                }
                metadata_path.write_text(json.dumps(metadata, indent=2, ensure_ascii=False))

                result = GenerationResult(
                    aesthetic_number=aesthetic.number,
                    aesthetic_name=aesthetic.name_en,
                    prompt_index=prompt_idx,
                    prompt=prompt,
                    image_path=str(image_path),
                    success=True,
                )
                state.completed.append(result)
                print(f"  ✓ Saved to {image_path}")

            except Exception as e:
                error_msg = str(e)
                print(f"  ✗ Failed: {error_msg}")
                result = GenerationResult(
                    aesthetic_number=aesthetic.number,
                    aesthetic_name=aesthetic.name_en,
                    prompt_index=prompt_idx,
                    prompt=prompt,
                    success=False,
                    error=error_msg,
                )
                state.failed.append(result)

            # Save state after each generation
            state.save(STATE_FILE)

            # Small delay between generations to avoid rate limiting
            if not dry_run:
                await asyncio.sleep(5)

    return state


def main():
    load_env()

    parser = argparse.ArgumentParser(
        description="Midjourney automation for 1001 Aesthetics encyclopedia"
    )
    parser.add_argument(
        "--start-from",
        type=int,
        default=50,
        help="Starting aesthetic number (default: 50)",
    )
    parser.add_argument(
        "--max-aesthetics",
        type=int,
        default=None,
        help="Maximum number of aesthetics to process",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Output directory (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--profile-dir",
        type=Path,
        default=DEFAULT_PROFILE_DIR,
        help=f"Browser profile directory (default: {DEFAULT_PROFILE_DIR})",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run browser in headless mode",
    )
    parser.add_argument(
        "--no-headless",
        action="store_true",
        help="Run browser in headed mode (override env)",
    )
    parser.add_argument(
        "--use-cdp",
        action="store_true",
        help="Connect to existing Chrome via CDP on port 9222",
    )
    parser.add_argument(
        "--cdp-port",
        type=int,
        default=9222,
        help="CDP port (default: 9222)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=600,
        help="Generation timeout in seconds (default: 600)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print prompts without generating images",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume from saved state file",
    )
    parser.add_argument(
        "--list-only",
        action="store_true",
        help="List aesthetics from start-from without generating",
    )

    args = parser.parse_args()

    # Determine headless mode
    headless = _headless()
    if args.headless:
        headless = True
    if args.no_headless:
        headless = False

    # Override timeout from args
    os.environ["MIDJOURNEY_GENERATION_TIMEOUT_SECONDS"] = str(args.timeout)
    if headless:
        os.environ["MIDJOURNEY_HEADLESS"] = "true"

    # Parse taxonomy
    print("Parsing taxonomy file...")
    aesthetics = parse_taxonomy(TAXONOMY_FILE)
    print(f"Found {len(aesthetics)} aesthetics total")

    # Load or create state
    if args.resume and STATE_FILE.exists():
        state = RunState.load(STATE_FILE)
        print(f"Resumed from state: current=#{state.current_aesthetic}, "
              f"completed={len(state.completed)}, failed={len(state.failed)}")
        if args.start_from != 50:
            state.current_aesthetic = args.start_from
    else:
        state = RunState(current_aesthetic=args.start_from)

    if args.list_only:
        filtered = [a for a in aesthetics if a.number >= args.start_from]
        if args.max_aesthetics:
            filtered = filtered[:args.max_aesthetics]
        for a in filtered:
            print(f"#{a.number:03d}: {a.name_en} | {a.name_pt} | Palette: {len(a.palette)} colors")
        return

    # Validate required env vars for non-dry-run
    if not args.dry_run and not args.use_cdp:
        required = ["MIDJOURNEY_PROMPT_SELECTOR", "MIDJOURNEY_GENERATE_SELECTOR", "MIDJOURNEY_DOWNLOAD_SELECTOR"]
        missing = [v for v in required if not os.environ.get(v)]
        if missing:
            print(f"ERROR: Missing required environment variables: {', '.join(missing)}")
            print("Set them in .env or export them before running.")
            print("You can find selectors by inspecting the Midjourney web UI elements.")
            sys.exit(1)

    # Run generation
    timeout_ms = args.timeout * 1000

    try:
        final_state = asyncio.run(run_generation(
            aesthetics=aesthetics,
            start_from=args.start_from,
            max_aesthetics=args.max_aesthetics,
            output_dir=args.output_dir,
            profile_dir=args.profile_dir,
            headless=headless,
            timeout_ms=timeout_ms,
            use_cdp=args.use_cdp,
            cdp_port=args.cdp_port,
            dry_run=args.dry_run,
            state=state,
        ))

        # Final summary
        print(f"\n{'='*60}")
        print("GENERATION COMPLETE")
        print(f"{'='*60}")
        print(f"Total aesthetics processed: {len([a for a in aesthetics if a.number >= args.start_from])}")
        print(f"Successful generations: {len(final_state.completed)}")
        print(f"Failed generations: {len(final_state.failed)}")

        if final_state.failed:
            print("\nFailed:")
            for f in final_state.failed:
                print(f"  #{f.aesthetic_number:03d} Prompt {f.prompt_index}: {f.error}")

        final_state.save(STATE_FILE)
        print(f"\nState saved to: {STATE_FILE}")
        print(f"Images saved to: {args.output_dir}")

    except KeyboardInterrupt:
        print("\nInterrupted by user. Saving state...")
        state.save(STATE_FILE)
        print(f"State saved to: {STATE_FILE}")
        sys.exit(130)
    except Exception as e:
        print(f"\nFatal error: {e}")
        state.save(STATE_FILE)
        sys.exit(1)


if __name__ == "__main__":
    main()