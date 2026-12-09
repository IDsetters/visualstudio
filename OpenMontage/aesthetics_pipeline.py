"""Taxonomy, editorial slots and safe filesystem operations for 1001 Aesthetics.

Originals stay in Eagle's watched folders; curated files are copied into NAME FINAL.
"""
from __future__ import annotations
import hashlib
import json
import os
import pathlib
import re
import shutil
import unicodedata
from typing import Any

IMG_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
FIXED_SLOT_ORDER = ["IMG-INTRO", "IMG-HERO", "IMG-FORM", "IMG-ANATOMY", "IMG-ARCHETYPE", "IMG-SENSORY", "IMG-FUNCTION", "IMG-FRAME"]
# Slots the legacy hand-curated FINAL folders also carry (seen in AFGHAN_FINAL
# and sibling aesthetics). They are real editorial slots even though the
# taxonomy-driven build_slots() doesn't generate them; they must be recognized,
# counted and published instead of silently ignored.
EXTRA_SLOT_ORDER = ["IMG-FASHION", "IMG-BEAUTY", "IMG-INTERIOR SPACES"]
# These sit right after IMG-FUNCTION (index 6) and before IMG-FRAME (index 7)
# in the encyclopedia's publication order — the "6.1"/"6.2"/"6.3" sub-index
# makes the filename itself sort there too, instead of the old hardcoded "0"
# (which sorted every extra slot's file before everything else, index 0).
EXTRA_SLOT_SUBINDEX = {"IMG-FASHION": "6.1", "IMG-BEAUTY": "6.2", "IMG-INTERIOR SPACES": "6.3"}
MAX_IMAGES_PER_SLOT = 3
DEFAULT_CORES = "ivory silk, espresso wool, sage linen, brushed brass"
SEO_DESCRIPTIONS = {
    "IMG-INTRO": "aesthetic title fashion art poster",
    "IMG-HERO": "iconic avant garde fashion editorial",
    "IMG-FORM": "silhouette structure sculptural fashion design",
    "IMG-ANATOMY": "fashion details tactile materials craftsmanship",
    "IMG-ARCHETYPE": "archetype portrait avant garde fashion",
    "IMG-SENSORY": "tactile sensory fashion editorial material atmosphere",
    "IMG-FUNCTION": "fashion identity lifestyle cultural expression",
    "IMG-FRAME": "aesthetic boundaries fashion visual culture",
    "IMG-SUBSTYLE": "substyle avant garde fashion editorial",
    "IMG-FINAL": "future heritage fashion editorial transformation",
    "IMG-FASHION": "fashion editorial garment styling",
    "IMG-BEAUTY": "beauty editorial portrait makeup hair",
    "IMG-INTERIOR SPACES": "interior spaces aesthetic environment design",
}
_TAXONOMY_CACHE: dict[str, Any] | None = None
_TAXONOMY_MTIME: float | None = None


def normalize_name(value: str) -> str:
    value = unicodedata.normalize("NFKD", value)
    return re.sub(r"[^a-z0-9]+", "", "".join(c for c in value if not unicodedata.combining(c)).lower())


def safe_filename(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", value)).strip(" .")[:240].rstrip(" .")


def taxonomy_path() -> pathlib.Path:
    """Localiza 1001aesthetics_taxonomy.txt sem depender de UMA letra de drive.

    TAXONOMY_PATH do .env vence; em seguida o acervo (AESTHETICS_ROOT), o
    caminho histórico em F:, a raiz do repositório e o acervo real em D:.
    Antes disso o arquivo só era procurado em F: e na raiz do repo — como a
    unidade F: não existe mais, load_taxonomy() devolvia {} e TODA a
    curadoria quebrava com "Estética ausente na taxonomia"."""
    candidatos = []
    configurado = os.getenv("TAXONOMY_PATH", "").strip()
    if configurado:
        candidatos.append(pathlib.Path(configurado))
    raiz = os.getenv("AESTHETICS_ROOT", "").strip()
    if raiz:
        candidatos.append(pathlib.Path(raiz) / "1001aesthetics_taxonomy.txt")
    candidatos.append(pathlib.Path(r"F:\1001 aesthetics.library\1001aesthetics_taxonomy.txt"))
    candidatos.append(pathlib.Path(__file__).resolve().parents[1] / "1001aesthetics_taxonomy.txt")
    candidatos.append(pathlib.Path(r"D:\IDsetters\LIVRO 1 - MODA EXTRAORDINÁRIA\1001 ESTÉTICAS\1001aesthetics_taxonomy.txt"))
    for candidato in candidatos:
        if candidato.is_file():
            return candidato
    return candidatos[0] if configurado else candidatos[-1]


def load_taxonomy(refresh: bool = False) -> dict[str, dict[str, Any]]:
    global _TAXONOMY_CACHE, _TAXONOMY_MTIME
    path = taxonomy_path()
    if not path.exists():
        print(f"AVISO: arquivo de taxonomia não encontrado em {path}; o catálogo das 1001 estéticas carregou vazio.")
        return {}
    mtime = path.stat().st_mtime
    if _TAXONOMY_CACHE is not None and not refresh and mtime == _TAXONOMY_MTIME:
        return _TAXONOMY_CACHE
    result = {}
    for block in re.split(r"\n(?=N° \d+)", path.read_text(encoding="utf-8-sig")):
        header = re.match(r"N° (\d+)\s*·\s*(.+?)\s*\|\s*(.*?)\s*·\s*PT:\s*([^\n]+)", block)
        if not header:
            continue
        number, name, description, name_pt = (part.strip() for part in header.groups())
        substyles = []
        match = re.search(r"Substyles \((\d+)\):\n((?:  .+\n?)+)", block)
        if match:
            for line in match.group(2).splitlines():
                substyle = re.match(r"^\s*\S+\s+(.+?)\s*\[", line)
                if substyle:
                    substyles.append(substyle.group(1).strip())
        palette_match = re.search(r"^🎨 (.+)$", block, re.MULTILINE)
        palette = [re.sub(r"#[0-9A-Fa-f]{6}", "", color).strip() for color in palette_match.group(1).split("·")] if palette_match else []
        archetype = re.search(r"^🃏 Archetype:\s*(.+)$", block, re.MULTILINE)
        url = re.search(r"https://\S+", block)
        result[name.upper()] = {"numero": number, "nome": name, "nome_pt": name_pt, "descricao": description, "substyles": substyles, "archetype": archetype.group(1).strip() if archetype else "Iconic Originator", "paleta": [color for color in palette if color], "notion_url": url.group(0) if url else None}
    _TAXONOMY_CACHE, _TAXONOMY_MTIME = result, mtime
    return result


def taxonomy_entry(name: str) -> dict[str, Any]:
    key = name.strip().upper()
    taxonomy = load_taxonomy()
    if key in taxonomy:
        return taxonomy[key]
    normalized = normalize_name(name)
    matches = [entry for entry in taxonomy.values() if normalize_name(entry["nome"]) == normalized]
    if len(matches) == 1:
        return matches[0]
    raise ValueError(f"Estética ausente na taxonomia: {name} (arquivo procurado: {taxonomy_path()})")


def resolve_range(start: str, end: str) -> list[dict[str, Any]]:
    # Accepts either the aesthetic's name or its taxonomy number at each end
    # ("29" through "1001"), per CURADORIA_1001.md — resolver_nome_por_numero
    # is a no-op for a non-digit string, so a name still passes through
    # untouched.
    start, end = resolver_nome_por_numero(start), resolver_nome_por_numero(end)
    entries = sorted(load_taxonomy().values(), key=lambda item: int(item["numero"]))
    positions = {normalize_name(item["nome"]): index for index, item in enumerate(entries)}
    first, last = normalize_name(start), normalize_name(end)
    if first not in positions or last not in positions:
        raise ValueError("Estética inicial ou final não encontrada na taxonomia")
    first, last = positions[first], positions[last]
    if first > last:
        raise ValueError("A estética inicial deve anteceder a final na taxonomia")
    return entries[first:last + 1]


def resolver_nome_por_numero(valor: str) -> str:
    """Aceita o número da taxonomia ('29', '1001') ou o próprio nome e devolve
    o nome oficial — permite escolher estética por nome OU número na UI."""
    texto = str(valor).strip()
    if not texto.isdigit():
        return texto
    alvo = int(texto)
    for entrada in load_taxonomy().values():
        if int(entrada["numero"]) == alvo:
            return entrada["nome"]
    raise ValueError(f"Não existe estética de número {alvo} na taxonomia")


def seo_filename(slot: dict[str, Any]) -> str:
    # Multi-word slot names (IMG-INTERIOR SPACES) must match in full before
    # falling back to the single-token prefix (IMG-SUBSTYLE ...).
    description = SEO_DESCRIPTIONS.get(slot["slot_name"]) or SEO_DESCRIPTIONS[slot["slot_name"].split()[0]]
    return safe_filename(f"{slot['nome_arquivo']} {description}")


def _slot_aesthetic_name(slot: dict[str, Any]) -> str:
    """Recover the full aesthetic name, including names with several words."""
    if slot.get("_estetica"):
        return slot["_estetica"]
    head = slot["nome_arquivo"].split(f" {slot['slot_name']}", 1)[0]
    return head.rsplit(" ", 1)[0]


def slot_pattern(slot: dict[str, Any]) -> re.Pattern[str]:
    """Match every file that belongs to a slot, in BOTH naming generations.

    Canonical (generated by build_slots/copy_selected_image):
        AFGHAN 1 IMG-HERO
        AFGHAN 1 IMG-HERO iconic avant garde fashion editorial   (SEO suffix)
        AFGHAN 4 IMG-ARCHETYPE Crossroads Keeper ...             (archetype)
    Legacy hand-curated FINAL folders (e.g. AFGHAN_FINAL), where the number is
    just a sequential index across the whole folder — NOT the slot index — and
    variants pile up to MAX_IMAGES_PER_SLOT images per slot:
        029AFGHAN 1 IMG-HERO INTRO        029AFGHAN 2 IMG-HERO 1
        029AFGHAN 3 IMG-HERO 2            029AFGHAN 12 IMG-FUNCTION (2)
        029AFGHAN 22 IMG-SUBSTYLE TEXTILE AFGHAN 1

    So the match is keyed on the SLOT NAME (and substyle/archetype when
    present), never on the leading numbers, and tolerates trailing variant
    markers (" 1", " 2", "(2)", "_v2") plus free SEO text.
    """
    slot_name = slot["slot_name"]
    prefix = slot_name.split()[0]  # IMG-INTRO / IMG-HERO / IMG-SUBSTYLE / ...
    if prefix == "IMG-SUBSTYLE":
        # Substyle identity is mandatory: TEXTILE AFGHAN != URBAN AFGHAN.
        head = rf"IMG-SUBSTYLE\s+{re.escape(slot['substyle'])}"
    elif prefix == "IMG-ARCHETYPE":
        # Archetype's official name was added after earlier curation runs.
        head = "IMG-ARCHETYPE"
    else:
        head = re.escape(slot_name)
    aesthetic = re.escape(_slot_aesthetic_name(slot))
    return re.compile(
        # The slot number accepts a sub-index ("6.1") as well as a plain
        # integer: EXTRA_SLOT_ORDER (IMG-FASHION/BEAUTY/IMG-INTERIOR SPACES)
        # is numbered "6.1"/"6.2"/"6.3" so it sorts between IMG-FUNCTION (6)
        # and IMG-FRAME (7) — their true editorial/publication position —
        # instead of the old hardcoded "0", which sorted before everything.
        rf"^(?:\d+\s*)?{aesthetic}\s+\d+(?:\.\d+)?\s+{head}(?:\s+\(\d+\)|\s+\d+|_v\d+)?(?:\s+.*)?$",
        re.IGNORECASE,
    )


def _legacy_kebab_pattern(slot: dict[str, Any], name: str) -> re.Pattern[str] | None:
    """Recognize the oldest "026-aeropunk-hero" / "020-adinkra-substyle-x" files.

    These predate the "026AEROPUNK 1 IMG-HERO" generation: the taxonomy number,
    a dash, the aesthetic slug, a dash, then the slot slug. Substyle slugs carry
    the full substyle name so different substyles never collide.
    """
    number = taxonomy_entry(name)["numero"]
    slug = normalize_name(name)
    prefix = slot["slot_name"].split()[0].removeprefix("IMG-").lower()
    if prefix == "SUBSTYLE":
        tail = f"substyle-{normalize_name(slot['substyle'])}"
    elif prefix == "ARCHETYPE":
        tail = "archetype"
    else:
        tail = re.escape(prefix.lower())
    return re.compile(rf"^{number}-{re.escape(slug)}-{tail}(?:-.*)?$", re.IGNORECASE)


def _file_hash(file: pathlib.Path) -> str | None:
    try:
        return hashlib.sha256(file.read_bytes()).hexdigest()
    except OSError:
        return None


def _perceptual_hash(file: pathlib.Path, size: int = 16) -> str | None:
    """A 256-bit average-hash of the image's PIXELS, not its bytes.

    _file_hash only catches byte-identical copies. It misses the exact same
    picture saved twice in different encodings - e.g. a raw Higgsfield/
    Midjourney download kept as its native .webp while an earlier run's
    curated copy of the same shot sits in the folder as .png: same content,
    completely different bytes, so the real duplicate slips past the
    sha256 pass and gets counted (and published) as a second, distinct
    variant - or even assigned to a different slot entirely, since nothing
    here checks slot membership. Decoding to pixels and hashing those
    catches it regardless of format, resolution or recompression.
    """
    try:
        from PIL import Image
        with Image.open(file) as imagem:
            pixels = list(imagem.convert("L").resize((size, size)).getdata())
    except Exception:
        return None
    media = sum(pixels) / len(pixels)
    return "".join("1" if px > media else "0" for px in pixels)


def _hamming_distance(a: str, b: str) -> int:
    return sum(1 for x, y in zip(a, b) if x != y)


# Two average-hashes this close (out of 256 bits) are the same picture
# re-encoded, not two different images: in the real duplicate this was
# tuned against, identical content measured 0, and the nearest *genuinely
# different* pair of real images in the same folder measured 19 - this
# sits safely in between.
PERCEPTUAL_DUP_THRESHOLD = 10


def _dedupe_by_content(files: list[pathlib.Path]) -> list[pathlib.Path]:
    """Collapse byte-identical copies to the first (oldest-sorted) one.

    The normalization step in curate_aesthetic re-derives "how many variants
    does this slot have" from how many files match the slot pattern on disk.
    When a previous run's own SEO-named copy is byte-identical to the legacy
    source it was copied from, both match the same slot and get counted as
    two separate "variants" — and every rerun of the Curadoria Editorial
    Inteligente pipeline recopies them again under a new " - N" suffix,
    multiplying the duplicates (the exact "3 webp copies per slot" bug).
    Only genuinely different images are real variants; same-content files
    are just the same picture under different names and must collapse to
    one, here, before anything downstream counts or copies them.
    """
    seen: dict[str, pathlib.Path] = {}
    unique: list[pathlib.Path] = []
    for file in files:
        digest = _file_hash(file)
        if digest is None:
            unique.append(file)
            continue
        if digest in seen:
            continue
        seen[digest] = file
        unique.append(file)
    return unique


def _variant_suffix_number(stem: str) -> int:
    """0 for the bare canonical name, else N for its own " - N" variant
    suffix — the exact (and only) marker _slot_target_name generates for an
    extra variant of the same slot. Used so the plain canonical file always
    sorts BEFORE its " - 2"/" - 3" siblings: a plain string comparison put
    them in the wrong order (" - 2.png" sorts before the bare ".png"
    because a space is lower than a period in ASCII), silently picking the
    WRONG file as "the first/primary variant" wherever find_slot_files()[0]
    is read — e.g. mover_slot bumping a brand-new variant to make room for
    an incoming drag instead of the actual oldest one.

    Deliberately narrow: legacy hand-curated names use their own other
    variant markers ("(2)", "_v2", a bare trailing " 1"/" 2") whose relative
    order already comes out right from the plain string comparison below —
    broadening this to catch them too reordered unrelated per-file sequence
    numbers that happen to end the same way (e.g. "...22 IMG-SUBSTYLE...1"
    is file #22, not variant 1)."""
    match = re.search(r"\s-\s(\d+)$", stem)
    return int(match.group(1)) if match else 0


def _slot_file_sort_key(file: pathlib.Path) -> tuple[int, int, str]:
    # Order by the legacy sequential number when present so variants keep
    # the curator's original 1,2,3 reading order; canonical SEO names keep
    # their slot index, which is equally stable. The variant suffix number
    # is the tie-breaker so same-slot variants keep the bare/canonical name
    # first, then " - 2", " - 3"... in order, instead of ASCII string order.
    legacy_number = re.match(r"^(\d+)", file.stem)
    slot_number = re.search(r"\s(\d+)\s+IMG-", file.stem, re.IGNORECASE)
    number = legacy_number or slot_number
    return (int(number.group(1)) if number else 0, _variant_suffix_number(file.stem), file.name.lower())


def _raw_slot_files(folder: pathlib.Path, slot: dict[str, Any]) -> list[pathlib.Path]:
    """Every file matching the slot's naming pattern, WITHOUT dedup — the raw
    on-disk reality, duplicates included. Internal: callers that need the
    curated view should use find_slot_files; callers cleaning up duplicates
    already on disk need this to see them."""
    if not folder.is_dir():
        return []
    pattern = slot_pattern(slot)
    files = [file for file in folder.iterdir() if file.is_file() and file.suffix.lower() in IMG_EXTS and pattern.match(file.stem)]
    if not files:
        # Fall back to the oldest kebab-case naming only when the modern
        # pattern found nothing, so it can never double-claim a variant.
        legacy = _legacy_kebab_pattern(slot, _slot_aesthetic_name(slot))
        if legacy:
            files = [file for file in folder.iterdir() if file.is_file() and file.suffix.lower() in IMG_EXTS and legacy.match(file.stem)]
    return sorted(files, key=_slot_file_sort_key)


def find_slot_files(folder: pathlib.Path, slot: dict[str, Any]) -> list[pathlib.Path]:
    """All DISTINCT images of one slot inside the FINAL folder, oldest-numbered first.

    Up to MAX_IMAGES_PER_SLOT images per slot are legitimate (variants chosen
    for the same slot). More than that means the folder wasn't really curated,
    so the extras are still returned and surfaced as a conflict by
    curated_inventory instead of being silently dropped. Byte-identical copies
    of the same picture are never counted as separate variants or conflicts —
    see _dedupe_by_content.
    """
    files = _raw_slot_files(folder, slot)
    if len(files) > 1:
        files = _dedupe_by_content(files)
    return files


def find_duplicate_slot_files(folder: pathlib.Path, slot: dict[str, Any]) -> list[pathlib.Path]:
    """Byte-identical copies already on disk for one slot, beyond the first
    (canonical) one — i.e. exactly what find_slot_files now discards, kept
    here so a cleanup routine can archive them instead of silently losing
    track of files already written to disk by an earlier buggy run."""
    files = _raw_slot_files(folder, slot)
    if len(files) <= 1:
        return []
    canonical = {file.resolve() for file in _dedupe_by_content(files)}
    return [file for file in files if file.resolve() not in canonical]


def _folder_keys(folder_name: str) -> set[str]:
    """Normalized identities a real folder may answer to.

    Handles every spelling found in the wild: "1GENESIS", "Afghan Aesthetic",
    "AFGHAN_FINAL", "AEROPUNK FINAL", "Afro-Brazilian". The taxonomy name
    "Afghan" must match the folder "Afghan Aesthetic", and a path that already
    points at ".../Afghan Aesthetic/AFGHAN_FINAL" must resolve to itself.
    """
    base = re.sub(r"^\d+", "", folder_name).strip()
    keys = {normalize_name(base)}
    without_final = re.sub(r"[\s_\-]+final$", "", base, flags=re.IGNORECASE).strip()
    keys.add(normalize_name(without_final))
    without_aesthetic = re.sub(r"[\s_\-]+aesthetic$", "", without_final, flags=re.IGNORECASE).strip()
    keys.add(normalize_name(without_aesthetic))
    keys.discard("")
    return keys


def resolve_aesthetic_folder(root: str | pathlib.Path, name: str) -> pathlib.Path:
    """Locate the aesthetic's folder under `root` — or `root` itself.

    `root` may be the library root (…/1001 ESTÉTICAS), the aesthetic folder
    (…/Afghan Aesthetic) or the curated FINAL folder (…/AFGHAN_FINAL); the UI
    lets the user paste any of the three.
    """
    root = pathlib.Path(root).expanduser().resolve()
    entry = taxonomy_entry(name)
    target = normalize_name(entry["nome"])
    if root.is_dir() and target in _folder_keys(root.name):
        return root
    direct = root / name
    if direct.is_dir():
        return direct
    matches = [folder for folder in root.iterdir() if folder.is_dir() and target in _folder_keys(folder.name)]
    if len(matches) != 1:
        raise FileNotFoundError(f"Pasta da estética não encontrada ou ambígua: {entry['nome']} em {root}")
    return matches[0]


def final_folder(folder: pathlib.Path, name: str) -> pathlib.Path:
    """The curated FINAL subfolder for one aesthetic, however it was spelled.

    Accepts "AFGHAN FINAL", "AFGHAN_FINAL", "ADINKRA_AESTHETIC_FINAL",
    "ABSTRACT_ART_FINAL" — i.e. NAME (optionally + AESTHETIC) + FINAL, with
    spaces/underscores/dashes as separators. Reuses the real folder when found
    (never forces a rename); otherwise returns the canonical "NAME FINAL".
    """
    entry_name = taxonomy_entry(name)["nome"]
    expected = safe_filename(f"{entry_name.upper()} FINAL")
    target = normalize_name(expected)
    # The user may select the curated FINAL directory itself. Returning a
    # hypothetical child here was the reason the UI showed zero images and the
    # publisher never converted the real files.
    if folder.is_dir() and re.search(r"[\s_\-]+final$", folder.name, re.IGNORECASE):
        if target in _folder_keys(folder.name) or normalize_name(entry_name) in _folder_keys(folder.name):
            return folder
    if folder.is_dir():
        matches = []
        for child in folder.iterdir():
            if not child.is_dir():
                continue
            keys = _folder_keys(child.name)
            # child "_AESTHETIC_FINAL" collapses to the bare aesthetic name.
            if target in keys or normalize_name(entry_name) in keys:
                matches.append(child)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            # Prefer the exact canonical spelling when several FINALs coexist.
            exact = [m for m in matches if normalize_name(m.name) == target]
            if len(exact) == 1:
                return exact[0]
    return folder / expected


def build_slots(name: str, colors: str | None = None) -> list[dict[str, Any]]:
    from editorial_prompts import build_prompt
    entry = taxonomy_entry(name)
    name = entry["nome"]
    colors = colors or ", ".join(entry["paleta"][:4]) or DEFAULT_CORES
    names = FIXED_SLOT_ORDER + [f"IMG-SUBSTYLE {substyle}" for substyle in entry["substyles"]] + ["IMG-FINAL"] + EXTRA_SLOT_ORDER
    slots = []
    for index, slot_name in enumerate(names):
        substyle = slot_name.removeprefix("IMG-SUBSTYLE ") if slot_name.startswith("IMG-SUBSTYLE ") else None
        suffix = f" {entry['archetype']}" if slot_name == "IMG-ARCHETYPE" else ""
        # The "Domains of Expression" trio (IMG-FASHION/BEAUTY/IMG-INTERIOR
        # SPACES) is appended at the end of the list so every slot before it
        # keeps the plain sequential index/nome_arquivo callers already rely
        # on (e.g. substyles at index 8+) — but its OWN filename number is the
        # "6.1"/"6.2"/"6.3" sub-index, so slot_pattern/find_slot_files still
        # sort and match it right after IMG-FUNCTION and before IMG-FRAME,
        # its true editorial/publication position.
        numero = EXTRA_SLOT_SUBINDEX.get(slot_name, str(index))
        slot = {"index": index, "slot_name": slot_name, "nome_arquivo": safe_filename(f"{name.upper()} {numero} {slot_name}{suffix}"), "archetype": entry["archetype"] if slot_name == "IMG-ARCHETYPE" else None, "substyle": substyle}
        slot["nome_seo"] = seo_filename(slot)
        slot["prompt"] = build_prompt(name, slot_name, colors, entry["archetype"], substyle, entry["descricao"])
        slots.append(slot)
    return slots


def curated_inventory(folder: pathlib.Path, name: str, create: bool = False) -> tuple[pathlib.Path, list[dict[str, Any]]]:
    """Slot grid for one aesthetic's FINAL folder.

    A slot is "preenchido" with 1..MAX_IMAGES_PER_SLOT images; only MORE than
    the maximum is a conflict (the curator must pick). `arquivos` always lists
    every image so the review grid and the Notion publisher can iterate all
    variants, while `arquivo`/`conflitos` keep their historical meaning for
    backwards compatibility.
    """
    destination = final_folder(folder, name)
    if create:
        destination.mkdir(parents=True, exist_ok=True)
    inventory = []
    for slot in build_slots(name):
        files = find_slot_files(destination, slot)
        inventory.append({
            **slot,
            "preenchido": 1 <= len(files) <= MAX_IMAGES_PER_SLOT,
            "arquivo": files[0].name if files else None,
            "arquivos": [file.name for file in files],
            "conflitos": [file.name for file in files] if len(files) > MAX_IMAGES_PER_SLOT else [],
        })
    return destination, inventory


def candidate_images(folder: pathlib.Path, name: str) -> list[pathlib.Path]:
    """Read candidates and legacy selections, excluding generated/output folders."""
    ignored = {"_webp_notion", "_substituidas", "_poster", "printed book"}
    files: dict[str, pathlib.Path] = {}
    for file in folder.rglob("*"):
        if not file.is_file() or file.suffix.lower() not in IMG_EXTS:
            continue
        relative = file.relative_to(folder)
        lowered = [part.lower() for part in relative.parts[:-1]]
        if any(part.startswith("_") or any(part.startswith(prefix) for prefix in ignored) for part in lowered):
            continue
        files[str(file)] = file
    return sorted(files.values(), key=lambda file: str(file).lower())


def copy_selected_image(source: pathlib.Path, destination: pathlib.Path, slot: dict[str, Any], suffix: str | None = None, variante: int = 1, total_variantes: int = 1) -> pathlib.Path:
    """Copy an image to the destination with SEO-optimized filename.
    
    If total_variantes > 1, adds a variant suffix ( - 1, - 2, etc.) to the filename.
    """
    base_name = slot['nome_seo']
    if total_variantes > 1:
        base_name = f"{base_name} - {variante}"
    target = destination / f"{base_name}{suffix or source.suffix.lower()}"
    if target.exists():
        if hashlib.sha256(target.read_bytes()).digest() == hashlib.sha256(source.read_bytes()).digest():
            return target
        raise FileExistsError(f"Destino já existe com outro conteúdo: {target}")
    destination.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    return target


def write_manifest(folder: pathlib.Path, name: str, report: dict[str, Any]) -> pathlib.Path:
    path = folder / "_curadoria.json"
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def find_legacy_selection(folder: pathlib.Path, name: str, slot: dict[str, Any]) -> list[pathlib.Path]:
    """Recognize old 026-name-slot files, never arbitrary fuzzy matches."""
    kind = slot["slot_name"].split()[0].removeprefix("IMG-").lower()
    number = taxonomy_entry(name)["numero"]
    if kind == "SUBSTYLE":
        substyle = normalize_name(slot["substyle"])
        return [file for file in folder.rglob("*") if file.is_file() and file.suffix.lower() in IMG_EXTS and normalize_name(file.stem).startswith(f"{number}{normalize_name(name)}substyle{substyle}")]
    return [file for file in folder.rglob("*") if file.is_file() and file.suffix.lower() in IMG_EXTS and normalize_name(file.stem).startswith(f"{number}{normalize_name(name)}{kind}")]


