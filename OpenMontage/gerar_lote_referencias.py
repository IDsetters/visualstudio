"""Locate optional palette and emblem references shared by CLI and web app."""
import os
import pathlib


def references_for(entry: dict) -> list[pathlib.Path]:
    palette_dir = pathlib.Path(os.getenv("PALETTE_DIR", r"C:\Users\ingri\Documents\IDsetters-HEX-Unique-ColorLibrary\IDcolorist-FINAL-Workflow-v5\06_FINAL\PNG_DETAIL_NAMED"))
    emblem_dir = pathlib.Path(os.getenv("EMBLEM_DIR", r"E:\project\my-old-site-to-make-wow-factor-new-version\aesthetic emblems"))
    number = int(entry["numero"])
    palettes = sorted(palette_dir.glob(f"{number:04d}_*.png")) if palette_dir.is_dir() else []
    emblems = [path for path in emblem_dir.glob(f"{number} *.png") if path.stem.startswith(f"{number} ")] if emblem_dir.is_dir() else []
    return [path for path in palettes[:1] + emblems[:1] if path.is_file()]
