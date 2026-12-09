"""Bounded, resumable Gemini generation for editorial slots missing in FINAL."""
from __future__ import annotations
import argparse
import asyncio
import json
import os
import pathlib
import sys
import time
from dotenv import load_dotenv
import aesthetics_pipeline as editorial
from gemini_image_generator import IMAGE_MODELS, DEFAULT_MODEL, ASPECT_RATIOS, DEFAULT_ASPECT_RATIO, generate_missing_slots


def references_for(entry: dict) -> list[pathlib.Path]:
    import gerar_lote_referencias
    return gerar_lote_referencias.references_for(entry)



async def run(args) -> int:
    try:
        entries = editorial.resolve_range(args.start_name, args.end_name) if args.start_name else []
        taxonomy = sorted(editorial.load_taxonomy().values(), key=lambda item: int(item["numero"]))
        if not args.start_name:
            entries = [entry for entry in taxonomy if args.start <= int(entry["numero"]) <= args.end]
        if args.test_one:
            entries = [entry for entry in taxonomy if int(entry["numero"]) == args.test_one]
    except ValueError as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 2
    if not entries:
        print("Nenhuma estética na faixa", file=sys.stderr)
        return 2
    failures = 0
    for index, entry in enumerate(entries, 1):
        try:
            folder = editorial.resolve_aesthetic_folder(args.root, entry["nome"])
        except FileNotFoundError as exc:
            print(str(exc), file=sys.stderr)
            failures += 1
            continue
        destination, slots = editorial.curated_inventory(folder, entry["nome"], create=True)
        conflicts = [slot for slot in slots if len(slot["conflitos"]) > 1]
        if conflicts:
            print(f"Conflitos exigem revisão: {', '.join(slot['slot_name'] for slot in conflicts)}", file=sys.stderr)
            failures += 1
            continue
        missing = [slot for slot in slots if not slot["preenchido"] and not slot["conflitos"]]
        print(f"[{index}/{len(entries)}] {entry['nome']}: {len(missing)} slots ausentes")
        result = await generate_missing_slots(missing, destination, args.model, references_for(entry), progress=lambda event: print(json.dumps(event, ensure_ascii=False), flush=True), max_retries=args.max_retries, aspect_ratio=args.aspect_ratio)
        failures += len(result["falhas"])
        print(json.dumps({"estetica": entry["nome"], **result}, ensure_ascii=False))
        time.sleep(args.interval)
    return 1 if failures else 0


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Gera somente slots ausentes com Gemini; nunca usa Imagen.")
    parser.add_argument("--start-name")
    parser.add_argument("--end-name")
    parser.add_argument("--start", type=int, default=1)
    parser.add_argument("--end", type=int, default=1)
    parser.add_argument("--test-one", type=int)
    parser.add_argument("--root", default=os.getenv("AESTHETICS_ROOT", r"D:\IDsetters\LIVRO 1 - MODA EXTRAORDINÁRIA\1001 ESTÉTICAS"))
    parser.add_argument("--model", choices=IMAGE_MODELS, default=DEFAULT_MODEL)
    parser.add_argument("--aspect-ratio", choices=ASPECT_RATIOS, default=DEFAULT_ASPECT_RATIO)
    parser.add_argument("--max-retries", type=int, default=3)
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--resume", action="store_true", help="Compatibilidade: arquivos existentes são sempre preservados e ignorados.")
    args = parser.parse_args()
    if bool(args.start_name) != bool(args.end_name):
        parser.error("--start-name e --end-name devem ser informados juntos")
    raise SystemExit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
