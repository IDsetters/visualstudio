#!/usr/bin/env python3
"""Vertex AI Batch Prediction image generation for the 1001 Aesthetics Encyclopedia.

Generates images in bulk through the managed Gemini batch endpoint
(``publishers/google/models/gemini-3.1-flash-image``) instead of the retired
Imagen ``:predict`` endpoint or the interactive AI Studio loop.

The flow is split into independent subcommands so a partial run can be resumed:

    build      write the JSONL + a per-line manifest from the taxonomy prompts
    submit     upload the JSONL to GCS and create the batch job (saves job name)
    poll       wait until the job reaches a terminal state
    download   fetch the output JSONL, decode images, place them per aesthetic
    run        build -> submit -> poll -> download

Auth (either works):
    * GOOGLE_APPLICATION_CREDENTIALS pointing at a service-account JSON key, or
    * `gcloud auth application-default login` (Application Default Credentials).

Verified constraints (Google Cloud docs, 2026-11):
    * Batch image output is limited to 1K resolution; 2K/4K are rejected.
    * The output JSONL does NOT echo your metadata, so image -> aesthetic
      mapping is preserved by line order (the manifest index) — see `download`.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import pathlib
import sys
import time
from datetime import datetime, timezone
from urllib.parse import quote

from dotenv import load_dotenv

load_dotenv()

import aesthetics_pipeline as editorial  # noqa: E402  (taxonomy + slots)
from tools.google_credentials import get_genai_client  # noqa: E402


# ── Configuration (overridable via .env) ─────────────────────────────────────
PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT", "aesthetics-encylopedia")
# Dedicated var so the batch endpoint can stay "global" without breaking the
# live generate_content / Imagen tools that rely on GOOGLE_CLOUD_LOCATION.
LOCATION = os.environ.get("BATCH_LOCATION", "global")
MODEL_ID = os.environ.get("BATCH_MODEL", "gemini-3.1-flash-image")
MODEL = f"publishers/google/models/{MODEL_ID}"

GCS_BUCKET = os.environ.get("BATCH_BUCKET", "aesthetics-encylopedia-batch")
GCS_INPUT_PREFIX = f"gs://{GCS_BUCKET}/input"
GCS_OUTPUT_PREFIX = f"gs://{GCS_BUCKET}/output"

ASPECT_RATIO = os.environ.get("BATCH_ASPECT_RATIO", "4:5")
# Batch only supports 1K for image output (docs + live errors confirm 2K/4K fail).
IMAGE_SIZE = os.environ.get("BATCH_IMAGE_SIZE", "1K").upper()

DEST_ROOT = os.environ.get(
    "AESTHETICS_ROOT",
    r"D:\IDsetters\LIVRO 1 - MODA EXTRAORDINÁRIA\1001 ESTÉTICAS",
)

WORK_DIR = pathlib.Path("batch_vertex")
WORK_DIR.mkdir(exist_ok=True)

DEFAULT_SLOTS = ["IMG-INTRO", "IMG-FINAL"]
DEFAULT_VERSIONS = 2


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _text_only_prompt(prompt: str) -> str:
    """Batch is text-only (no palette/emblem attached as images), so reword the
    'attached' hints to point at the palette that is embedded as text instead."""
    return (
        prompt.replace(
            "Use the attached color palette and emblem as native visual references",
            "Use the color palette given below as the native chromatic language",
        )
        .replace("Use the attached color palette", "Use the color palette given below")
        .replace("Use the attached palette", "Use the color palette given below")
    )


def _request_line(prompt: str) -> dict:
    """One Vertex batch JSONL line: {"request": <GenerateContentRequest>}."""
    return {
        "request": {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseModalities": ["IMAGE"],
                "imageConfig": {
                    "aspectRatio": ASPECT_RATIO,
                    "imageSize": IMAGE_SIZE,
                },
            },
        }
    }


def _aesthetics_entries(start: int, end: int, test_one: int | None = None) -> list[dict]:
    entries = sorted(editorial.load_taxonomy().values(), key=lambda e: int(e["numero"]))
    if test_one:
        return [e for e in entries if int(e["numero"]) == test_one]
    return [e for e in entries if start <= int(e["numero"]) <= end]


def _access_token() -> str:
    from tools.google_credentials import get_access_token

    token, _ = get_access_token()
    return token


def _parse_gs_uri(uri: str) -> tuple[str, str]:
    # "gs://bucket/path/" -> ("bucket", "path/")
    assert uri.startswith("gs://"), uri
    rest = uri[len("gs://"):]
    bucket, _, key = rest.partition("/")
    return bucket, key


def _gcs_upload(local: pathlib.Path, gs_uri: str) -> str:
    import httpx

    bucket, key = _parse_gs_uri(gs_uri)
    url = f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o"
    resp = httpx.post(
        url,
        params={"uploadType": "media", "name": key},
        headers={"Authorization": f"Bearer {_access_token()}"},
        content=local.read_bytes(),
        timeout=180.0,
        follow_redirects=True,
    )
    resp.raise_for_status()
    print(f"[OK] Upload para {gs_uri}")
    return gs_uri


def _gcs_list(gs_prefix: str) -> list[str]:
    import httpx

    bucket, prefix = _parse_gs_uri(gs_prefix)
    url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o"
    names: list[str] = []
    page_token: str | None = None
    while True:
        params: dict = {"prefix": prefix}
        if page_token:
            params["pageToken"] = page_token
        resp = httpx.get(
            url,
            params=params,
            headers={"Authorization": f"Bearer {_access_token()}"},
            timeout=60.0,
        )
        resp.raise_for_status()
        data = resp.json()
        names.extend(item["name"] for item in data.get("items", []))
        page_token = data.get("nextPageToken")
        if not page_token:
            return names


def _gcs_download(gs_uri: str) -> bytes:
    import httpx

    bucket, key = _parse_gs_uri(gs_uri)
    url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{quote(key, safe='')}"
    resp = httpx.get(
        url,
        params={"alt": "media"},
        headers={"Authorization": f"Bearer {_access_token()}"},
        timeout=300.0,
    )
    resp.raise_for_status()
    return resp.content


def _current() -> dict:
    p = WORK_DIR / "current.json"
    if not p.exists():
        print("[ERRO] Execute 'build' primeiro.", file=sys.stderr)
        sys.exit(1)
    return json.loads(p.read_text(encoding="utf-8"))


def _job_meta() -> dict:
    p = WORK_DIR / "job.json"
    if not p.exists():
        print("[ERRO] Execute 'submit' primeiro.", file=sys.stderr)
        sys.exit(1)
    return json.loads(p.read_text(encoding="utf-8"))


def build(start: int, end: int, slots: list[str], versions: int, test_one: int | None = None) -> int:
    entries = _aesthetics_entries(start, end, test_one)
    if not entries:
        print("[ERRO] Nenhuma estética no intervalo.", file=sys.stderr)
        return 2

    stamp = _now()
    jsonl_path = WORK_DIR / f"requests_{stamp}.jsonl"
    manifest_path = WORK_DIR / f"manifest_{stamp}.json"
    manifest: list[dict] = []

    with jsonl_path.open("w", encoding="utf-8") as fh:
        for entry in entries:
            name = entry["nome"]
            colors = ", ".join(entry["paleta"][:4]) or editorial.DEFAULT_CORES
            slot_map = {s["slot_name"]: s for s in editorial.build_slots(name, colors)}
            for slot_name in slots:
                slot = slot_map.get(slot_name)
                if slot is None:
                    print(f"[AVISO] Slot {slot_name} não existe para {name}; ignorado.", file=sys.stderr)
                    continue
                prompt = _text_only_prompt(slot["prompt"])
                for version in range(1, versions + 1):
                    fh.write(json.dumps(_request_line(prompt), ensure_ascii=False) + "\n")
                    manifest.append(
                        {
                            "line": len(manifest),
                            "aesthetic": int(entry["numero"]),
                            "name": name,
                            "slot": slot_name,
                            "slot_index": slot["index"],
                            "version": version,
                            "nome_arquivo": f"{slot['nome_arquivo']}_v{version}.png",
                        }
                    )

    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (WORK_DIR / "current.json").write_text(
        json.dumps(
            {"jsonl": str(jsonl_path), "manifest": str(manifest_path), "timestamp": stamp},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"[OK] JSONL   : {jsonl_path} ({len(manifest)} linhas)")
    print(f"[OK] Manifest: {manifest_path}")
    print(f"[INFO] Proporção={ASPECT_RATIO} resolução={IMAGE_SIZE} (batch só aceita 1K)")
    return 0


def submit(display_name: str | None = None) -> int:
    from google.genai import types

    cur = _current()
    jsonl_path = pathlib.Path(cur["jsonl"])
    gcs_obj = _gcs_upload(jsonl_path, f"{GCS_INPUT_PREFIX}/{jsonl_path.name}")

    client = get_genai_client(location=LOCATION, force_vertex=True)
    job = client.batches.create(
        model=MODEL,
        src=gcs_obj,
        config=types.CreateBatchJobConfig(
            display_name=display_name or f"1001-aesthetics-{_now()}",
            dest=GCS_OUTPUT_PREFIX + "/",
        ),
    )
    state = job.state.name if getattr(job, "state", None) else None
    (WORK_DIR / "job.json").write_text(
        json.dumps(
            {
                "name": job.name,
                "state": state,
                "model": MODEL,
                "src": gcs_obj,
                "dest": GCS_OUTPUT_PREFIX + "/",
                "created": _now(),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"[OK] Batch job criado: {job.name}")
    print(f"     Estado inicial.: {state}")
    print(f"     Acompanhe com : python gerar_lote_batch_vertex.py poll")
    return 0


TERMINAL_STATES = {
    "JOB_STATE_SUCCEEDED",
    "JOB_STATE_FAILED",
    "JOB_STATE_CANCELLED",
    "JOB_STATE_EXPIRED",
}


def poll(interval: int = 15, timeout: int = 86400) -> int:
    job_name = _job_meta()["name"]
    client = get_genai_client(location=LOCATION, force_vertex=True)
    started = time.time()
    while True:
        job = client.batches.get(name=job_name)
        state = job.state.name if getattr(job, "state", None) else "?"
        stats = getattr(job, "completion_stats", None)
        stats_line = ""
        if stats is not None:
            stats_line = (
                f" (ok={stats.successful_count}, fail={stats.failed_count}, "
                f"incomplete={stats.incomplete_count})"
            )
        print(f"[{state}] {job_name}{stats_line}")
        if state in TERMINAL_STATES:
            return 0 if state == "JOB_STATE_SUCCEEDED" else 1
        if time.time() - started > timeout:
            print("[ERRO] Timeout aguardando o job.", file=sys.stderr)
            return 1
        time.sleep(interval)


def _extract_image(line_obj: dict) -> tuple[bytes | None, str | None]:
    """Pull the first base64 image out of a batch output line, defensively."""
    response = line_obj.get("response")
    if isinstance(response, str):
        try:
            response = json.loads(response)
        except Exception:
            response = None
    if isinstance(response, dict):
        for candidate in response.get("candidates") or []:
            content = (candidate or {}).get("content") or {}
            for part in content.get("parts") or []:
                inline = part.get("inlineData") or part.get("inline_data")
                if not isinstance(inline, dict):
                    continue
                data = inline.get("data")
                if not isinstance(data, str):
                    continue
                try:
                    return base64.b64decode(data), (
                        inline.get("mimeType") or inline.get("mime_type") or "image/png"
                    )
                except Exception:
                    continue

    def _walk(node, depth=0):
        if depth > 14:
            return None
        if isinstance(node, dict):
            mime = node.get("mimeType") or node.get("mime_type") or ""
            data = node.get("data")
            if isinstance(data, str) and ("image" in mime or "inline" in mime.lower()):
                try:
                    blob = base64.b64decode(data)
                    if blob:
                        return blob, mime or "image/png"
                except Exception:
                    pass
            for v in node.values():
                found = _walk(v, depth + 1)
                if found:
                    return found
        elif isinstance(node, list):
            for v in node:
                found = _walk(v, depth + 1)
                if found:
                    return found
        return None

    return _walk(line_obj) or (None, None)


def _dest_for(meta: dict) -> pathlib.Path:
    try:
        folder = editorial.final_folder(
            editorial.resolve_aesthetic_folder(DEST_ROOT, meta["name"]), meta["name"]
        )
    except (FileNotFoundError, ValueError):
        folder = pathlib.Path(DEST_ROOT) / editorial.safe_filename(f"{meta['name'].upper()} FINAL")
    return folder / meta["nome_arquivo"]


def download() -> int:
    job_name = _job_meta()["name"]
    cur = _current()
    manifest = json.loads(pathlib.Path(cur["manifest"]).read_text(encoding="utf-8"))
    by_line = {m["line"]: m for m in manifest}

    client = get_genai_client(location=LOCATION, force_vertex=True)
    job = client.batches.get(name=job_name)
    out_prefix = (
        job.output_info.gcs_output_directory if getattr(job, "output_info", None) else None
    ) or (GCS_OUTPUT_PREFIX + "/")
    out_prefix = out_prefix.rstrip("/")

    print(f"[INFO] Listando objetos em {out_prefix}")
    names = _gcs_list(out_prefix.rstrip("/") + "/")
    jsonl_names = [n for n in names if n.endswith(".jsonl")]
    if not jsonl_names:
        jsonl_names = [n for n in names if "prediction" in n.lower() or "result" in n.lower()]
    if not jsonl_names:
        print("[ERRO] Nenhum arquivo .jsonl de saída encontrado em", out_prefix, file=sys.stderr)
        return 1

    results = {"ok": 0, "fail": 0}
    failures: list[dict] = []
    line_idx = 0
    bucket = _parse_gs_uri(out_prefix)[0]
    for name in sorted(jsonl_names):
        raw_bytes = _gcs_download(f"gs://{bucket}/{name}")
        for raw in raw_bytes.decode("utf-8").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            meta = by_line.get(line_idx)
            line_idx += 1
            try:
                obj = json.loads(raw)
            except Exception as ex:
                failures.append({"line": line_idx - 1, "error": f"json inválido: {ex}"})
                results["fail"] += 1
                continue
            if meta is None:
                failures.append({"line": line_idx - 1, "error": "sem manifest correspondente"})
                results["fail"] += 1
                continue
            image_bytes, _mime = _extract_image(obj)
            if image_bytes:
                dest = _dest_for(meta)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(image_bytes)
                results["ok"] += 1
                print(f"[OK] {dest.name}")
            else:
                failures.append(
                    {
                        "aesthetic": meta["aesthetic"],
                        "name": meta["name"],
                        "slot": meta["slot"],
                        "version": meta["version"],
                        "status": obj.get("status"),
                    }
                )
                results["fail"] += 1

    print(json.dumps(results, ensure_ascii=False, indent=2))
    if failures:
        fp = WORK_DIR / "falhas.json"
        fp.write_text(json.dumps(failures, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[INFO] Falhas registradas em {fp}")
    return 0 if results["fail"] == 0 else 1


def _add_range_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--start", type=int, default=50, help="Número inicial da estética (padrão 50)")
    parser.add_argument("--end", type=int, default=542, help="Número final da estética (padrão 542)")
    parser.add_argument("--test-one", type=int, help="Testar com uma única estética (ex: 50)")


def _add_slot_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--slots",
        default=",".join(DEFAULT_SLOTS),
        help="Slots separados por vírgula (padrão: IMG-INTRO,IMG-FINAL)",
    )
    parser.add_argument(
        "--versions",
        type=int,
        default=DEFAULT_VERSIONS,
        help="Versões por slot/aesthetic (padrão: 2)",
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="gerar_lote_batch_vertex.py",
        description="Gera imagens em lote via Vertex AI Batch Prediction (gemini-3.1-flash-image).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    b = sub.add_parser("build", help="gera JSONL + manifest a partir dos prompts")
    _add_range_args(b)
    _add_slot_args(b)

    s = sub.add_parser("submit", help="sobe JSONL para GCS e cria o batch job")
    s.add_argument("--display-name", help="Nome do job no console")

    p = sub.add_parser("poll", help="aguarda o job terminar")
    p.add_argument("--interval", type=int, default=15, help="Segundos entre polls (padrão 15)")
    p.add_argument("--timeout", type=int, default=86400, help="Timeout total em segundos")

    sub.add_parser("download", help="baixa o resultado e distribui as imagens")

    r = sub.add_parser("run", help="build -> submit -> poll -> download")
    _add_range_args(r)
    _add_slot_args(r)
    r.add_argument("--display-name", help="Nome do job no console")
    r.add_argument("--poll-interval", type=int, default=15)
    r.add_argument("--poll-timeout", type=int, default=86400)

    args = parser.parse_args()

    if args.command == "build":
        return build(args.start, args.end, args.slots.split(","), args.versions, args.test_one)

    if args.command == "submit":
        return submit(args.display_name)

    if args.command == "poll":
        return poll(args.interval, args.timeout)

    if args.command == "download":
        return download()

    if args.command == "run":
        slots = args.slots.split(",")
        if build(args.start, args.end, slots, args.versions, args.test_one):
            return 1
        if submit(args.display_name):
            return 1
        if poll(args.poll_interval, args.poll_timeout):
            print("[ERRO] O job terminou com erro. Use 'download' para coletar o que houver de resultado.", file=sys.stderr)
        return download()

    parser.print_help()
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n[ABORTADO] Progresso salvo em batch_vertex/.", file=sys.stderr)
        raise SystemExit(130)