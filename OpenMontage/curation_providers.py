"""Multi-provedor de visão para a curadoria editorial das 1001 Aesthetics.

Preserva 100% o caminho Gemini que já existia no pipeline_imagens e adiciona:

1. ``ollama``        — modelos de visão locais via API compatível com OpenAI.
2. ``openai_compat`` — QUALQUER endpoint compatível com OpenAI (NVIDIA NIM,
   Muse, OpenRouter, gateways corporativos), configurável por .env/UI.

A cadeia é configurada por ``CURATION_PROVIDERS`` (ex.: ``gemini,ollama,
openai_compat``). Um provedor que falhe por cota, rate limit, auth ou timeout
entrega o trabalho ao próximo em vez de derrubar o job — e entra em cooldown
curto para não ser chamado novamente enquanto estiver esgotado.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx
from PIL import Image, ImageOps

from lib.env_loader import load_env

load_env()

# Cooldown por provedor (epoch seconds). Um 429/401/5xx coloca o provedor em
# pausa para que o resto do lote não gaste tempo batendo na mesma parede.
_cooldown_ate: dict[str, float] = {}
_modelo_ollama_cache: str | None = None

DEFAULT_VISION_MODEL = "gemini-2.5-flash"

# Chaves "AQ." (express mode do Vertex AI) não são aceitas no endpoint
# generativelanguage — lá exigem Authorization: Bearer e rejeitam ?key=.
# No endpoint express do Vertex elas autenticam pelo próprio ?key= da URL,
# com modelo fixo do catálogo express (ignora CURATION_VISION_MODEL).
VERTEX_EXPRESS_BASE = "https://aiplatform.googleapis.com/v1/publishers/google/models"
VERTEX_EXPRESS_MODEL = "gemini-3.1-flash-lite"


def _agora() -> float:
    return time.time()


def _em_cooldown(nome: str) -> bool:
    return _cooldown_ate.get(nome, 0.0) > _agora()


def _colocar_em_cooldown(nome: str, segundos: float = 60.0) -> None:
    _cooldown_ate[nome] = _agora() + segundos


def resetar_cooldowns() -> None:
    _cooldown_ate.clear()


def imagem_data_url(caminho: Path, max_lado: int = 768, qualidade: int = 82) -> str:
    """Thumbnail JPEG em data-URL (alpha composto sobre fundo branco)."""
    with Image.open(caminho) as fonte:
        imagem = ImageOps.exif_transpose(fonte)
        imagem.thumbnail((max_lado, max_lado))
        if "A" in imagem.getbands() or "transparency" in imagem.info:
            rgba = imagem.convert("RGBA")
            fundo = Image.new("RGBA", rgba.size, "white")
            fundo.alpha_composite(rgba)
            imagem = fundo.convert("RGB")
        else:
            imagem = imagem.convert("RGB")
        buffer = io.BytesIO()
        imagem.save(buffer, format="JPEG", quality=qualidade, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _partir_data_url(data_url: str) -> tuple[str, str]:
    """Separa uma data-URL (``data:<mime>;base64,<b64>``) em ``(mime, b64)``.

    ``inline_data.data`` da API Gemini/Vertex espera só o base64 puro — mandar
    a data-URL inteira (com o prefixo ``data:...;base64,``) é rejeitado com
    HTTP 400 INVALID_ARGUMENT (TYPE_BYTES).
    """
    cabecalho, _, b64 = data_url.partition(",")
    mime = cabecalho.removeprefix("data:").removesuffix(";base64") or "image/jpeg"
    return mime, b64


def _resultado_padrao(**kwargs: Any) -> dict[str, Any]:
    resultado: dict[str, Any] = {"aprovado": False, "confianca": 0.0, "slot_index": None, "motivo": ""}
    # Chaves extras vindas do modelo (ex.: "estetica" no saneamento) são preservadas.
    resultado.update({chave: valor for chave, valor in kwargs.items() if valor is not None})
    try:
        resultado["confianca"] = max(0.0, min(1.0, float(resultado["confianca"])))
    except (TypeError, ValueError):
        resultado["confianca"] = 0.0
    if resultado["slot_index"] is not None:
        try:
            resultado["slot_index"] = int(resultado["slot_index"])
        except (TypeError, ValueError):
            resultado["slot_index"] = None
    return resultado


def _extrair_json(texto: str) -> dict[str, Any] | None:
    """Aceita JSON puro, cercado por ```json, ou embutido em texto do modelo."""
    if not isinstance(texto, str):
        return None
    inicio = texto.find("{")
    if inicio < 0:
        return None
    try:
        resultado, _ = json.JSONDecoder().raw_decode(texto[inicio:])
    except json.JSONDecodeError:
        return None
    return resultado if isinstance(resultado, dict) else None


def _slot_e_valido(slot_index: Any, slots: list[dict[str, Any]]) -> bool:
    return isinstance(slot_index, int) and any(slot["index"] == slot_index for slot in slots)


def construir_prompt_auditoria(nome_estetica: str, criterio: str, slots: list[dict[str, Any]]) -> str:
    """Prompt de auditoria editorial: defeitos + aderência + adequação ao slot."""
    lista_slots = "\n".join(
        f'- slot_index {slot["index"]}: "{slot["slot_name"]}" — {str(slot.get("prompt") or "")[:400]}'
        for slot in slots
    )
    return (
        "You are the editorial quality auditor of a collectible 1001-aesthetics art book.\n"
        f"AESTHETIC UNDER REVIEW: {nome_estetica}\n"
        f"EDITORIAL CRITERION: {criterio}\n\n"
        "Judge the attached image on three axes:\n"
        "1. TECHNICAL QUALITY: sharpness, exposure, framing; reject blur, noise, "
        "watermarks, text/logos, borders, collage seams or broken anatomy.\n"
        "2. AESTHETIC ADHERENCE: does the visual language (silhouettes, materials, "
        "environment, palette, photographic language) belong unmistakably to the named "
        "aesthetic? Reject generic fashion, generic luxury, costume or neighboring aesthetics.\n"
        "3. SLOT FIT: choose the ONE empty slot this image would serve best, considering "
        "each slot's editorial intent below.\n\n"
        f"AVAILABLE SLOTS:\n{lista_slots}\n\n"
        "Answer ONLY with JSON: "
        '{"aprovado": true|false, "confianca": 0.0-1.0, "slot_index": <int or null>, '
        '"motivo": "<one short sentence in Portuguese>"}.\n'
        "If the image fails quality or adherence, set aprovado=false and slot_index=null."
    )


def _chave_gemini() -> str:
    return (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()


async def _auditar_gemini(caminho: Path, prompt: str) -> dict[str, Any]:
    chave = _chave_gemini()
    if not chave:
        raise RuntimeError("Gemini sem credencial (GEMINI_API_KEY/GOOGLE_API_KEY)")
    headers = {"Content-Type": "application/json"}
    if chave.startswith("AQ."):
        # Chaves "AQ." (express mode do Vertex AI) rodam no endpoint express
        # do Vertex, autenticando pelo parâmetro ?key= da URL — no endpoint
        # generativelanguage elas são rejeitadas como credencial inválida.
        # Modelo fixo do catálogo express (ignora CURATION_VISION_MODEL).
        modelo = VERTEX_EXPRESS_MODEL
        url = f"{VERTEX_EXPRESS_BASE}/{modelo}:generateContent?key={chave}"
    else:
        modelo = (
            os.getenv("CURATION_VISION_MODEL", "").strip()
            or os.getenv("GEMINI_VISION_MODEL", "").strip()
            or DEFAULT_VISION_MODEL
        )
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent"
        headers["x-goog-api-key"] = chave
    mime, imagem_b64 = _partir_data_url(imagem_data_url(caminho))
    payload = {
        "contents": [
            {
                # Vertex (inclusive express mode) exige "role" em cada Content;
                # generativelanguage tolera a ausência, então é seguro nos dois.
                "role": "user",
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": mime, "data": imagem_b64}},
                ]
            }
        ],
        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 700, "responseMimeType": "application/json"},
    }
    async with httpx.AsyncClient(timeout=90.0) as client:
        resposta = await client.post(url, json=payload, headers=headers)
    if resposta.status_code in {401, 403, 429} or resposta.status_code >= 500:
        raise RuntimeError(f"Gemini HTTP {resposta.status_code}: {resposta.text[:200]}")
    try:
        resposta.raise_for_status()
    except httpx.HTTPStatusError as erro:
        # httpx embute a URL completa (com ?key=...) na mensagem padrão desse
        # erro — nunca deixar propagar sem redigir a chave antes de chegar a
        # logs, exceptions ou à UI (testar_provedores/status_provedores).
        raise RuntimeError(f"Gemini HTTP {resposta.status_code}: {resposta.text[:200]}") from erro
    dados = resposta.json()
    texto = ""
    for candidato in dados.get("candidates") or []:
        for parte in (candidato.get("content") or {}).get("parts") or []:
            texto += parte.get("text") or ""
    dados_json = _extrair_json(texto)
    if not dados_json:
        raise ValueError("Gemini não retornou o JSON de auditoria esperado")
    return _resultado_padrao(
        aprovado=bool(dados_json.get("aprovado")),
        confianca=dados_json.get("confianca", 0.0),
        slot_index=dados_json.get("slot_index"),
        motivo=str(dados_json.get("motivo", ""))[:400],
    )


_PREFIXOS_PROIBIDOS_ALT_TEXT = (
    "image of",
    "a photo of",
    "a photograph of",
    "photo of",
    "illustration depicting",
    "illustration of",
    "picture of",
    "this image shows",
    "this is an image",
)


async def gerar_legenda_acessibilidade(caminho: Path, nome_estetica: str, slot_name: str) -> str:
    """Real English alt-text for one curated image, via Gemini/Vertex Express
    (same auth/endpoint routing as _auditar_gemini, including the "AQ."
    express-mode key path and its fixed gemini-3.1-flash-lite model).

    Downscales to <=512px/JPEG q80 before sending — this cuts vision tokens
    hard without losing the visual detail a 1-2 sentence description needs.
    Screen-reader oriented: concrete subject, silhouette, fabric/texture,
    palette, pose, lighting, setting — never the generic "Image of..."
    boilerplate a vision model defaults to when not told otherwise.
    """
    chave = _chave_gemini()
    if not chave:
        raise RuntimeError("Gemini sem credencial (GEMINI_API_KEY/GOOGLE_API_KEY)")
    prompt = (
        f"Aesthetic: {nome_estetica} | Slot: {slot_name}\n\n"
        "Write ONE accessible alt-text description of this image for a screen-reader "
        "user who cannot see it. Two to four sentences, no more than ~500 characters "
        "total. Describe concretely what is actually visible — subject, silhouette, "
        "fabric/texture, color palette, pose, lighting and setting — using fashion/"
        "design vocabulary appropriate to the named aesthetic. Plain text only: no "
        "quotes, no markdown, no trailing period-less fragments. Never start with "
        "'Image of', 'A photo of', 'Illustration depicting' or any similar preamble — "
        "start directly with the subject itself."
    )
    headers = {"Content-Type": "application/json"}
    if chave.startswith("AQ."):
        modelo = VERTEX_EXPRESS_MODEL
        url = f"{VERTEX_EXPRESS_BASE}/{modelo}:generateContent?key={chave}"
    else:
        modelo = (
            os.getenv("CURATION_VISION_MODEL", "").strip()
            or os.getenv("GEMINI_VISION_MODEL", "").strip()
            or DEFAULT_VISION_MODEL
        )
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent"
        headers["x-goog-api-key"] = chave
    mime, imagem_b64 = _partir_data_url(imagem_data_url(caminho, max_lado=512, qualidade=80))
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": mime, "data": imagem_b64}},
                ],
            }
        ],
        "generationConfig": {"temperature": 0.4, "maxOutputTokens": 400},
    }
    async with httpx.AsyncClient(timeout=60.0) as client:
        resposta = await client.post(url, json=payload, headers=headers)
    try:
        resposta.raise_for_status()
    except httpx.HTTPStatusError as erro:
        raise RuntimeError(f"Gemini HTTP {resposta.status_code}: {resposta.text[:200]}") from erro
    dados = resposta.json()
    texto = ""
    for candidato in dados.get("candidates") or []:
        for parte in (candidato.get("content") or {}).get("parts") or []:
            texto += parte.get("text") or ""
    texto = " ".join(texto.split()).strip().strip('"')
    if not texto:
        raise ValueError("Gemini não retornou legenda de acessibilidade")
    for prefixo in _PREFIXOS_PROIBIDOS_ALT_TEXT:
        if texto.lower().startswith(prefixo):
            texto = texto[len(prefixo):].lstrip(" ,:-").capitalize()
            break
    return _truncar_na_fronteira(texto, 500)


def _truncar_na_fronteira(texto: str, limite: int) -> str:
    """Cut at the last sentence end (or, failing that, the last word) at or
    before `limite` — never mid-word/mid-sentence like a bare texto[:limite]
    did, which is exactly what made alt-text read as cut in half whenever the
    model ran even one character over the target length."""
    if len(texto) <= limite:
        return texto
    trecho = texto[:limite]
    corte = max(trecho.rfind(". "), trecho.rfind("! "), trecho.rfind("? "))
    if corte == -1:
        corte = trecho.rfind(" ")
    return trecho[:corte + 1].rstrip() if corte != -1 else trecho


def construir_prompt_classificacao(nome_estetica: str, slots: list[dict[str, Any]]) -> str:
    """Prompt de classificação PURA (sem gate de qualidade): decide a qual slot
    editorial uma imagem crua/não-nomeada pertence, para organizar automaticamente
    arquivos brutos (downloads do Midjourney/Higgsfield jogados direto na pasta
    _FINAL) sem exigir que o usuário classifique um por um. Nunca escolhe
    vencedor entre variantes do mesmo slot — isso continua manual, na grade."""
    lista_slots = "\n".join(
        f'- slot_index {slot["index"]}: "{slot["slot_name"]}" — {str(slot.get("prompt") or "")[:300]}'
        for slot in slots
    )
    return (
        "You are organizing raw, not-yet-named images into the editorial slot "
        "grid of a collectible 1001-aesthetics art book.\n"
        f"AESTHETIC: {nome_estetica}\n\n"
        "Look at the attached image and decide which ONE editorial slot below it "
        "best belongs to, based on subject matter and composition — NOT technical "
        "quality (a human reviews quality separately, later, in a review grid).\n\n"
        f"AVAILABLE SLOTS:\n{lista_slots}\n\n"
        "Answer ONLY with JSON: "
        '{"slot_index": <int>, "confianca": 0.0-1.0, "motivo": "<one short sentence in Portuguese>"}.\n'
        "Always pick the closest-fitting slot_index, even if imperfect — never null."
    )


async def classificar_slot_arquivo_bruto(caminho: Path, nome_estetica: str, slots: list[dict[str, Any]]) -> dict[str, Any]:
    """Classifica UMA imagem crua/órfã no slot editorial a que ela pertence.

    Gemini/Vertex Express apenas (mesmo roteamento de auth/modelo de
    ``gerar_legenda_acessibilidade``, incluindo o caminho de chave "AQ." do
    Vertex Express com o modelo fixo ``gemini-3.1-flash-lite`` do catálogo
    express). Miniatura <=512px/JPEG q80 antes de enviar — mantém o custo por
    imagem mínimo o suficiente para rodar numa pasta _FINAL inteira bagunçada
    sem custar caro. Nunca escolhe um vencedor entre variantes do mesmo slot —
    só responde "a qual slot esta ÚNICA imagem pertence", deixando a escolha
    entre variantes para a revisão humana na grade."""
    chave = _chave_gemini()
    if not chave:
        raise RuntimeError("Gemini sem credencial (GEMINI_API_KEY/GOOGLE_API_KEY)")
    prompt = construir_prompt_classificacao(nome_estetica, slots)
    headers = {"Content-Type": "application/json"}
    if chave.startswith("AQ."):
        modelo = VERTEX_EXPRESS_MODEL
        url = f"{VERTEX_EXPRESS_BASE}/{modelo}:generateContent?key={chave}"
    else:
        modelo = (
            os.getenv("CURATION_VISION_MODEL", "").strip()
            or os.getenv("GEMINI_VISION_MODEL", "").strip()
            or DEFAULT_VISION_MODEL
        )
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent"
        headers["x-goog-api-key"] = chave
    mime, imagem_b64 = _partir_data_url(imagem_data_url(caminho, max_lado=512, qualidade=80))
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": mime, "data": imagem_b64}},
                ],
            }
        ],
        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 300, "responseMimeType": "application/json"},
    }
    async with httpx.AsyncClient(timeout=60.0) as client:
        resposta = await client.post(url, json=payload, headers=headers)
    try:
        resposta.raise_for_status()
    except httpx.HTTPStatusError as erro:
        raise RuntimeError(f"Gemini HTTP {resposta.status_code}: {resposta.text[:200]}") from erro
    dados = resposta.json()
    texto = ""
    for candidato in dados.get("candidates") or []:
        for parte in (candidato.get("content") or {}).get("parts") or []:
            texto += parte.get("text") or ""
    dados_json = _extrair_json(texto)
    if not dados_json:
        raise ValueError("Gemini não retornou classificação de slot")
    resultado = _resultado_padrao(
        confianca=dados_json.get("confianca", 0.0),
        slot_index=dados_json.get("slot_index"),
        motivo=str(dados_json.get("motivo", ""))[:300],
    )
    if not _slot_e_valido(resultado.get("slot_index"), slots):
        resultado["slot_index"] = None
    return resultado


def _validar_base_url(base_url: str) -> str:
    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Base URL inválida: {base_url!r}")
    return base_url.rstrip("/")


async def _descobrir_modelo_ollama(base_url: str) -> str:
    """Primeiro modelo de visão disponível no Ollama (cacheado por processo)."""
    global _modelo_ollama_cache
    if _modelo_ollama_cache:
        return _modelo_ollama_cache
    async with httpx.AsyncClient(timeout=10.0) as client:
        resposta = await client.get(f"{base_url}/models")
    resposta.raise_for_status()
    ids = [item.get("id", "") for item in (resposta.json() or {}).get("data") or []]
    padrao_visao = re.compile(r"vl|vision|llava|minicpm|moondream|gemma|qwen|llama", re.IGNORECASE)
    escolhido = next((mid for mid in ids if padrao_visao.search(mid)), ids[0] if ids else "")
    if not escolhido:
        raise RuntimeError("Ollama não tem nenhum modelo carregado (ollama pull <modelo-vision>)")
    _modelo_ollama_cache = escolhido
    return escolhido


async def _auditar_openai_compat(
    caminho: Path,
    prompt: str,
    *,
    base_url: str,
    api_key: str,
    modelo: str,
    descobrir_modelo: bool = False,
) -> dict[str, Any]:
    """Serve Ollama local e qualquer endpoint compatível com OpenAI (NIM, Muse...)."""
    base = _validar_base_url(base_url)
    if not modelo:
        if not descobrir_modelo:
            raise RuntimeError("Modelo de visão não configurado para o provedor OpenAI-compat")
        modelo = await _descobrir_modelo_ollama(base)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    corpo = {
        "model": modelo,
        "temperature": 0.1,
        "max_tokens": 700,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": imagem_data_url(caminho), "detail": "low"}},
                ],
            }
        ],
    }
    async with httpx.AsyncClient(timeout=120.0) as client:
        resposta = await client.post(f"{base}/chat/completions", json=corpo, headers=headers)
    if resposta.status_code in {401, 403, 429} or resposta.status_code >= 500:
        raise RuntimeError(f"OpenAI-compat HTTP {resposta.status_code}: {resposta.text[:200]}")
    resposta.raise_for_status()
    dados = resposta.json()
    try:
        texto = dados["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise ValueError("OpenAI-compat não retornou conteúdo de texto") from None
    dados_json = _extrair_json(texto if isinstance(texto, str) else "")
    if not dados_json:
        raise ValueError("OpenAI-compat não retornou o JSON de auditoria esperado")
    return _resultado_padrao(
        aprovado=bool(dados_json.get("aprovado")),
        confianca=dados_json.get("confianca", 0.0),
        slot_index=dados_json.get("slot_index"),
        motivo=str(dados_json.get("motivo", ""))[:400],
    )


def _configuracoes_provedores() -> list[tuple[str, Callable[..., Any], dict[str, Any]]]:
    ordem = [
        nome.strip().lower()
        for nome in os.getenv("CURATION_PROVIDERS", "gemini,ollama,openai_compat").split(",")
        if nome.strip()
    ]
    configuracoes: list[tuple[str, Callable[..., Any], dict[str, Any]]] = []
    for nome in ordem:
        if nome == "gemini":
            if _chave_gemini():
                configuracoes.append(("gemini", _auditar_gemini, {}))
        elif nome == "ollama":
            base = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1").strip()
            if base:
                modelo_env = os.getenv("OLLAMA_VISION_MODEL", "").strip()
                configuracoes.append((
                    "ollama",
                    _auditar_openai_compat,
                    {
                        "base_url": base,
                        "api_key": os.getenv("OLLAMA_API_KEY", "").strip() or "ollama",
                        "modelo": modelo_env,
                        "descobrir_modelo": not modelo_env,
                    },
                ))
        elif nome == "openai_compat":
            base = os.getenv("OPENAI_COMPAT_BASE_URL", "").strip()
            chave = os.getenv("OPENAI_COMPAT_API_KEY", "").strip()
            modelo = os.getenv("OPENAI_COMPAT_VISION_MODEL", "").strip()
            if base and chave and modelo:
                configuracoes.append((
                    "openai_compat",
                    _auditar_openai_compat,
                    {"base_url": base, "api_key": chave, "modelo": modelo},
                ))
    return configuracoes


async def auditar_imagem(
    caminho: Path,
    slots: list[dict[str, Any]],
    criterio: str,
    nome_estetica: str = "",
    prompt: str | None = None,
) -> dict[str, Any]:
    """Audita UMA imagem com o primeiro provedor saudável da cadeia.

    Falhas de infraestrutura (cota, auth, timeout, 5xx) passam para o próximo
    provedor; um "não" do modelo é uma resposta legítima e NÃO dispara fallback.
    ``prompt`` permite usar a cadeia com um pedido livre (triagem do saneamento).
    """
    texto_prompt = prompt if prompt is not None else construir_prompt_auditoria(nome_estetica, criterio, slots)
    falhas: list[str] = []
    for nome, funcao, kwargs in _configuracoes_provedores():
        if _em_cooldown(nome):
            falhas.append(f"{nome}: em cooldown")
            continue
        for tentativa in range(2):
            try:
                resultado = await funcao(caminho, texto_prompt, **kwargs)
                resultado["provedor"] = nome
                if not _slot_e_valido(resultado.get("slot_index"), slots):
                    resultado["slot_index"] = None
                return resultado
            except (httpx.HTTPError, RuntimeError, ValueError) as erro:
                # Defesa em profundidade: redige qualquer "?key=..." que ainda
                # tenha escapado para a mensagem antes de armazenar/propagar.
                mensagem = re.sub(r"key=[^&\s'\"]+", "key=***", f"{nome}: {type(erro).__name__}: {erro}")
                if tentativa == 0:
                    await asyncio.sleep(1.5)
                    continue
                falhas.append(mensagem)
                if any(codigo in mensagem for codigo in ("429", "401", "403", "HTTP 5")):
                    _colocar_em_cooldown(nome)
                break
    raise RuntimeError(
        "Nenhum provedor de visão disponível para a curadoria. "
        f"Tentativas: {'; '.join(falhas) or 'nenhum provedor configurado em CURATION_PROVIDERS'}. "
        "Configure GEMINI_API_KEY, suba o Ollama (OLLAMA_BASE_URL) ou preencha OPENAI_COMPAT_*."
    )


async def _analisar_imagem_compat(caminho: Path, slots: list[dict[str, Any]], criterio: str) -> dict[str, Any]:
    """Assinatura compatível com pipeline_imagens._analisar_imagem_gemini."""
    return await auditar_imagem(Path(caminho), slots, criterio)


def status_provedores() -> dict[str, Any]:
    ordem = [
        nome.strip().lower()
        for nome in os.getenv("CURATION_PROVIDERS", "gemini,ollama,openai_compat").split(",")
        if nome.strip()
    ]
    chave = _chave_gemini()
    modelo_gemini = (
        VERTEX_EXPRESS_MODEL
        if chave.startswith("AQ.")
        else os.getenv("CURATION_VISION_MODEL", "").strip() or DEFAULT_VISION_MODEL
    )
    detalhes = {
        "gemini": {"configurado": bool(chave), "modelo": modelo_gemini},
        "ollama": {
            "configurado": bool(os.getenv("OLLAMA_BASE_URL", "").strip()),
            "base_url": os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1"),
            "modelo": os.getenv("OLLAMA_VISION_MODEL", "").strip() or "(auto-detectar)",
        },
        "openai_compat": {
            "configurado": bool(os.getenv("OPENAI_COMPAT_BASE_URL", "").strip() and os.getenv("OPENAI_COMPAT_API_KEY", "").strip()),
            "base_url": os.getenv("OPENAI_COMPAT_BASE_URL", ""),
            "modelo": os.getenv("OPENAI_COMPAT_VISION_MODEL", ""),
        },
    }
    return {"ordem": ordem, "provedores": detalhes, "cooldowns": {k: max(0, int(v - _agora())) for k, v in _cooldown_ate.items() if v > _agora()}}


async def testar_provedores() -> dict[str, Any]:
    """Roda um PNG 8x8 pela cadeia inteira — a UI confirma qual provedor está
    realmente respondendo antes de gastar um lote caro de curadoria."""
    from PIL import ImageDraw

    with Image.new("RGB", (8, 8), "steelblue") as imagem:
        ImageDraw.Draw(imagem).rectangle((2, 2, 5, 5), fill="white")
        buffer = io.BytesIO()
        imagem.save(buffer, format="PNG")
    import tempfile

    handle = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    handle.write(buffer.getvalue())
    handle.close()
    caminho = Path(handle.name)
    try:
        resultado = await auditar_imagem(caminho, [], "teste de conectividade", "teste")
        return {"ok": True, "resultado": resultado, "status": status_provedores()}
    except RuntimeError as erro:
        return {"ok": False, "erro": str(erro), "status": status_provedores()}
    finally:
        try:
            caminho.unlink()
        except OSError:
            pass