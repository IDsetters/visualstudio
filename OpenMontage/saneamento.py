"""Saneamento global do acervo 1001 Aesthetics — Passo 1 do workflow.

Garante que cada imagem esteja na pasta da estética certa ANTES da curadoria
editorial, sem apagar nada e com rastro completo para reversão:

1. Triagem por nome — o próprio nome do arquivo denuncia a estética de origem
   ('amazonian-...' dentro de Botanical, 'adinkra-...' dentro de Cabaret,
   '029AFGHAN 2 IMG-HERO...' dentro de Baroque). O catálogo vem da taxonomia
   oficial (1001aesthetics_taxonomy.txt), nunca de uma lista fixa.
2. Verificação por visão (opcional, limitada) para arquivos genéricos sem nome
   (hf_*.png), usando a cadeia multi-provedor de curation_providers.
3. Movimentação segura e auditável — todo movimento é registrado no
   _move_log.json da pasta de origem, com dados suficientes para reverter.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import re
import shutil
import unicodedata
from collections import defaultdict
from datetime import datetime
from typing import Any, Awaitable, Callable

import aesthetics_pipeline as editorial
from aesthetics_pipeline import IMG_EXTS, load_taxonomy, normalize_name

PASTA_EX_FINAL = "_ex-FINAL (nao escolhidas)"
LOG_MOVER = "_move_log.json"

# Chamadas de visão concorrentes por estética. Sem isso, cada imagem genérica
# (hf_*) esperava a resposta de rede da anterior em série — inviável em
# acervos grandes (500 estéticas x dezenas de hf_* cada). Mais alto porque
# uma rate-limit do Gemini já cai sozinha pro próximo provedor da cadeia
# (cooldown automático) — seguro para rodar sem supervisão (ex.: durante a
# noite), só adiciona retries, nunca derruba o job.
CONCORRENCIA_VISION = 16

# Um match por nome (token único, confiança 0.75-0.8) que dispara a partir de
# mais do que esse número de pastas de ORIGEM diferentes, todas apontando pro
# mesmo alvo, é tratado como termo genérico/ferramenta de IA (ex.: "black" em
# "The New Black", "Flux" em "Flux_Dev_...", "Lucid Origin") em vez de um
# misfile de verdade — que tipicamente vem concentrado em poucas pastas (um
# lote específico exportado com nome errado). Calculado a partir do próprio
# acervo em cada varredura, sem lista fixa de palavras.
LIMITE_DISPERSAO_ORIGENS = 3

AuditVisao = Callable[[pathlib.Path, list[dict[str, Any]], str], Awaitable[dict[str, Any]]]


def catalogo_por_slug() -> dict[str, dict[str, Any]]:
    """{slug normalizado da estética: entrada completa da taxonomia}."""
    catalogo: dict[str, dict[str, Any]] = {}
    for entrada in load_taxonomy().values():
        catalogo[normalize_name(entrada["nome"])] = entrada
    return catalogo


def _tokens_de(texto: str) -> list[str]:
    """Tokens minúsculos sem acento — '011Abstract-Art 20 IMG-HERO' ->
    ['011', 'abstract', 'art', '20', 'img', 'hero']."""
    plano = unicodedata.normalize("NFKD", texto)
    plano = "".join(caractere for caractere in plano if not unicodedata.combining(caractere)).lower()
    return re.findall(r"[a-z0-9]+", plano)


# Palavras que aparecem em QUALQUER estética (nomes de slot/extensão) e nunca
# identificam uma estética por si sós.
_PALAVRAS_ESTRUTURAIS = {
    "img", "intro", "hero", "form", "anatomy", "archetype", "sensory",
    "function", "frame", "substyle", "fashion", "beauty", "interior",
    "spaces", "final", "aesthetic", "webp", "png", "jpg", "jpeg",
    "poster", "printed", "book", "hf", "2026", "2025", "ex",
}


def detectar_estetica_pelo_nome(
    stem: str,
    estetica_atual: str,
    catalogo: dict[str, dict[str, Any]],
    sequencias: dict[str, list[str]] | None = None,
    indice: dict[str, list[str]] | None = None,
) -> tuple[str | None, float, str]:
    """Descobre se o nome do arquivo denuncia OUTRA estética do catálogo.

    Devolve (nome_da_estetica_outra, confianca, motivo) ou (None, 0.0, "").
    ``sequencias`` permite passar os tokens da taxonomia pré-computados —
    recomputá-los para TODAS as 1001 estéticas em CADA arquivo tornava a
    varredura do acervo inviável.
    """
    tokens = _tokens_de(stem)
    if not tokens:
        return None, 0.0, ""
    tokens_proprios = set(_tokens_de(estetica_atual))
    slug_atual = normalize_name(estetica_atual)
    if sequencias is None:
        sequencias = _sequencias_catalogo(catalogo)
    if indice is None:
        indice = _indice_de_tokens(sequencias)
    # Índice invertido: apenas as estéticas que contêm algum token do arquivo
    # são candidatas — comparar o arquivo contra TODAS as 1001 estéticas
    # tornava a varredura do acervo inviável.
    alcancaveis: set[str] = set()
    for token in tokens:
        alcancaveis.update(indice.get(token, ()))
    alcancaveis.discard(slug_atual)
    # 1) O nome completo da outra estética aparece como sequência de tokens.
    for slug in alcancaveis:
        nome_tokens = sequencias[slug]
        tamanho = len(nome_tokens)
        for inicio in range(0, len(tokens) - tamanho + 1):
            if tokens[inicio : inicio + tamanho] == nome_tokens:
                return (
                    catalogo[slug]["nome"],
                    0.95,
                    f"o nome do arquivo contém a estética '{catalogo[slug]['nome']}'",
                )
    # 2) Um token distintivo (>=5 letras) pertence ao nome de outra estética;
    #    tokens curtos só contam na posição de prefixo (logo após o número).
    for slug in sorted(alcancaveis):
        conjunto = set(sequencias[slug])
        for indice_token, token in enumerate(tokens):
            if token not in conjunto or token in _PALAVRAS_ESTRUTURAIS or token in tokens_proprios:
                continue
            if len(token) >= 5:
                return (
                    catalogo[slug]["nome"],
                    0.8,
                    f"o token '{token}' do arquivo pertence à estética '{catalogo[slug]['nome']}'",
                )
            if len(token) >= 4 and indice_token <= 1:
                return (
                    catalogo[slug]["nome"],
                    0.75,
                    f"o prefixo '{token}' indica a estética '{catalogo[slug]['nome']}'",
                )
    return None, 0.0, ""


def _sequencias_catalogo(catalogo: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    """Tokens de cada nome da taxonomia, pré-computados UMA vez por varredura."""
    return {
        slug: _tokens_de(entrada["nome"])
        for slug, entrada in catalogo.items()
        if _tokens_de(entrada["nome"])
    }


def _indice_de_tokens(sequencias: dict[str, list[str]]) -> dict[str, list[str]]:
    """token -> [slugs de estéticas cujo nome contém esse token]."""
    indice: dict[str, list[str]] = {}
    for slug, tokens in sequencias.items():
        for token in set(tokens):
            indice.setdefault(token, []).append(slug)
    return indice


def pastas_de_estetica(root: str | pathlib.Path) -> list[pathlib.Path]:
    raiz = pathlib.Path(root).expanduser()
    if not raiz.is_dir():
        raise FileNotFoundError(f"Raiz do acervo não existe: {root}")
    return sorted(
        pasta
        for pasta in raiz.iterdir()
        if pasta.is_dir() and not pasta.name.startswith(("_", "."))
    )


def _nome_estetica_da_pasta(
    pasta: pathlib.Path,
    catalogo: dict[str, dict[str, Any]],
) -> str | None:
    """Nome oficial da taxonomia para a pasta (1GENESIS -> GENESIS)."""
    for chave in editorial._folder_keys(pasta.name):
        entrada = catalogo.get(chave)
        if entrada:
            return entrada["nome"]
    return None


def _pasta_por_identidade(root: str | pathlib.Path, catalogo: dict[str, dict[str, Any]]) -> dict[str, pathlib.Path]:
    mapeamento: dict[str, pathlib.Path] = {}
    for pasta in pastas_de_estetica(root):
        for chave in editorial._folder_keys(pasta.name):
            mapeamento.setdefault(chave, pasta)
    return mapeamento


def _arquivos_triageis(pasta: pathlib.Path, incluir_final: bool = False) -> list[tuple[pathlib.Path, str]]:
    """(arquivo, contexto) triáveis: soltos na raiz + _ex-FINAL (+ FINAL opcional).

    As subpastas internas iniciadas por '_' (webp_notion, substituidas...) nunca
    são triadas — elas são saída do pipeline, não acervo bruto.
    """
    achados: list[tuple[pathlib.Path, str]] = []
    for arquivo in pasta.iterdir():
        if arquivo.is_file() and arquivo.suffix.lower() in IMG_EXTS:
            achados.append((arquivo, "raiz"))
    ex_final = pasta / PASTA_EX_FINAL
    if ex_final.is_dir():
        for arquivo in ex_final.rglob("*"):
            if arquivo.is_file() and arquivo.suffix.lower() in IMG_EXTS:
                achados.append((arquivo, PASTA_EX_FINAL))
    if incluir_final:
        for filho in pasta.iterdir():
            if not (filho.is_dir() and re.search(r"[\s_-]+final$", filho.name, re.IGNORECASE)):
                continue
            for arquivo in filho.rglob("*"):
                relativo = arquivo.relative_to(filho)
                if any(parte.startswith("_") for parte in relativo.parts[:-1]):
                    continue
                if arquivo.is_file() and arquivo.suffix.lower() in IMG_EXTS:
                    achados.append((arquivo, filho.name))
    return achados


def _arquivo_corrompido_rapido(caminho: pathlib.Path) -> str:
    """Triagem barata (só stat): zero bytes. A verificação completa com PIL
    roda apenas nos arquivos que serão movidos — abrir TODAS as imagens do
    acervo tornaria a prévia inviável em bibliotecas grandes."""
    try:
        if caminho.stat().st_size == 0:
            return "arquivo com zero bytes"
    except OSError as erro:
        return f"inacessível: {erro}"
    return ""


def _arquivo_corrompido(caminho: pathlib.Path) -> str:
    """Verificação completa (PIL verify) — usada antes de mover um arquivo."""
    rapido = _arquivo_corrompido_rapido(caminho)
    if rapido:
        return rapido
    try:
        from PIL import Image

        with Image.open(caminho) as imagem:
            imagem.verify()
    except (OSError, ValueError) as erro:
        return f"imagem ilegível/corrompida: {erro}"
    return ""


def _destino_para(
    pasta_por_identidade: dict[str, pathlib.Path],
    nome_outra: str,
    contexto: str,
) -> pathlib.Path | None:
    """Pasta de destino na estética correta (preserva _ex-FINAL quando veio de lá)."""
    pasta = pasta_por_identidade.get(normalize_name(nome_outra))
    if not pasta:
        return None
    if contexto and contexto not in {"raiz"} and contexto.startswith("_"):
        return pasta / contexto
    return pasta


async def _audit_cadeia(caminho: pathlib.Path, slots: list[dict[str, Any]], criterio: str) -> dict[str, Any]:
    from curation_providers import auditar_imagem

    return await auditar_imagem(caminho, slots, criterio)


async def _verificar_por_visao(
    caminho: pathlib.Path,
    estetica_atual: str,
    nomes_candidatos: list[str],
    audit: AuditVisao | None,
) -> tuple[str | None, float, str]:
    """Pergunta à IA de visão a qual estética a imagem realmente pertence."""
    prompt = (
        "You are classifying a fashion photograph into one of the 1001 aesthetics of an art book.\n"
        f"CANDIDATE AESTHETICS (official names): {', '.join(nomes_candidatos[:60])}\n"
        f"The image currently sits in the folder of: {estetica_atual}\n\n"
        "Decide which aesthetic the image's visual language truly belongs to "
        "(silhouettes, materials, environment, palette, photographic language). "
        "If it genuinely belongs to the current folder's aesthetic, return that same name.\n"
        "Answer ONLY with JSON: "
        '{"estetica": "<official name or null>", "confianca": 0.0-1.0, "motivo": "<short sentence in Portuguese>"}.'
    )
    if audit is None or audit is _audit_cadeia:
        from curation_providers import auditar_imagem

        resultado = await auditar_imagem(caminho, [], "", prompt=prompt)
    else:
        resultado = await audit(caminho, [], prompt)
    nome = str(resultado.get("estetica") or "").strip()
    if not nome:
        return None, 0.0, ""
    return nome, float(resultado.get("confianca") or 0.0), str(resultado.get("motivo") or "verificação por visão")


async def plano_saneamento(
    root: str | pathlib.Path,
    incluir_final: bool = False,
    usar_vision: bool = False,
    limite_vision: int = 30,
    audit: AuditVisao | None = None,
    limite_esteticas: int | None = None,
    on_progresso: Callable[[int, int], None] | None = None,
    inicio_esteticas: int = 1,
) -> dict[str, Any]:
    """Passo 1 do workflow: levanta (sem mover nada) o que está fora de lugar.

    - Nome do arquivo denuncia outra estética -> movimento sugerido com confiança.
    - Arquivos genéricos (hf_*.png / soltos na raiz) -> verificação opcional por
      visão, limitada por estética para controlar custo.
    - Imagens corrompidas/zero bytes -> listadas para decisão humana, nunca movidas.
    - ``inicio_esteticas`` (1-based, posição na lista ordenada alfabeticamente)
      + ``limite_esteticas`` (quantidade a partir daí) permitem rodar uma FAIXA
      do acervo (ex.: estéticas 51 a 500) em vez de só "as N primeiras" —
      essencial pra dividir acervos gigantes em lotes que rodam em paralelo ou
      durante a noite sem reprocessar o que já foi feito.
    - ``on_progresso(concluidas, total)`` é chamado após cada pasta de estética
      processada — permite a UI mostrar avanço real em vez de parecer travada
      numa barra "0/1" até o fim da varredura inteira.
    """
    catalogo = catalogo_por_slug()
    if not catalogo:
        raise RuntimeError("Taxonomia das 1001 estéticas vazia — não é possível sanear sem o catálogo.")
    nomes = sorted(entrada["nome"] for entrada in catalogo.values())
    sequencias = _sequencias_catalogo(catalogo)
    indice_tokens = _indice_de_tokens(sequencias)
    pasta_por_identidade = _pasta_por_identidade(root, catalogo)
    pastas = pastas_de_estetica(root)
    if inicio_esteticas and inicio_esteticas > 1:
        pastas = pastas[inicio_esteticas - 1:]
    if limite_esteticas:
        pastas = pastas[: max(0, limite_esteticas)]
    plano: dict[str, Any] = {
        "raiz": str(pathlib.Path(root)),
        "incluir_final": incluir_final,
        "esteticas": [],
        "total_movimentos": 0,
        "corrompidos": 0,
        "avisos": [],
    }
    # --- Passagem 1: coleta candidatos por nome em TODO o acervo, sem decidir
    # destino ainda. Precisa ver o acervo inteiro antes de saber se um token é
    # um misfile real (concentrado em poucas pastas de origem) ou um termo
    # genérico/nome de ferramenta de IA (disperso por dezenas de pastas).
    info_pastas: list[dict[str, Any]] = []
    dispersao_origens: dict[str, set[str]] = defaultdict(set)
    for pasta in pastas:
        nome_estetica = _nome_estetica_da_pasta(pasta, catalogo)
        if not nome_estetica:
            plano["avisos"].append(f"Pasta '{pasta.name}' não casou com nenhuma estética da taxonomia; ignorada.")
            continue
        triados = _arquivos_triageis(pasta, incluir_final)
        corrompidos: list[dict[str, Any]] = []
        candidatos_nome: list[dict[str, Any]] = []
        pendentes_vision: list[tuple[pathlib.Path, str]] = []
        for arquivo, contexto in triados:
            problema = _arquivo_corrompido_rapido(arquivo)
            if problema:
                corrompidos.append({"arquivo": str(arquivo), "problema": problema})
                continue
            nome_outra, confianca, motivo = detectar_estetica_pelo_nome(arquivo.stem, nome_estetica, catalogo, sequencias, indice_tokens)
            if nome_outra:
                candidatos_nome.append({
                    "arquivo": arquivo,
                    "contexto": contexto,
                    "nome_outra": nome_outra,
                    "confianca": confianca,
                    "motivo": motivo,
                })
                dispersao_origens[normalize_name(nome_outra)].add(normalize_name(nome_estetica))
                continue
            if usar_vision and (arquivo.stem.lower().startswith("hf_") or contexto == "raiz"):
                pendentes_vision.append((arquivo, contexto))
        info_pastas.append({
            "pasta": pasta,
            "nome_estetica": nome_estetica,
            "triados": triados,
            "corrompidos": corrompidos,
            "candidatos_nome": candidatos_nome,
            "pendentes_vision": pendentes_vision,
        })

    # --- Passagem 2: com a dispersão calculada, decide o que é misfile real
    # (confiança 0.95 de nome completo entra direto; token único só entra se
    # concentrado em poucas pastas de origem) e roda a verificação por visão.
    total_pastas = len(info_pastas)
    if on_progresso:
        # Reporta o total assim que a varredura por nome termina — sem isso a
        # UI ficava em "0/0" até a PRIMEIRA pasta inteira (com suas chamadas
        # de visão) terminar, parecendo travada mesmo estando viva.
        on_progresso(0, total_pastas)
    for indice_pasta, info in enumerate(info_pastas):
        pasta = info["pasta"]
        nome_estetica = info["nome_estetica"]
        triados = info["triados"]
        corrompidos = info["corrompidos"]
        pendentes_vision = info["pendentes_vision"]
        if on_progresso:
            # Marca "entrando" nesta pasta ANTES das chamadas de visão (que
            # podem levar minutos numa pasta com muitas hf_*) — sem isso o
            # contador só avança DEPOIS que a pasta inteira termina, e a UI
            # fica muda o tempo todo em que a pasta mais lenta está rodando.
            on_progresso(indice_pasta, total_pastas)
        deslocados: list[dict[str, Any]] = []
        ambiguos: list[dict[str, Any]] = []
        for candidato in info["candidatos_nome"]:
            arquivo = candidato["arquivo"]
            contexto = candidato["contexto"]
            nome_outra = candidato["nome_outra"]
            confianca = candidato["confianca"]
            motivo = candidato["motivo"]
            qtd_origens = len(dispersao_origens[normalize_name(nome_outra)])
            if confianca < 0.95 and qtd_origens > LIMITE_DISPERSAO_ORIGENS:
                ambiguos.append({
                    "arquivo": str(arquivo),
                    "nome_outra": nome_outra,
                    "motivo": (
                        f"{motivo} — descartado: termo dispara de {qtd_origens} pastas de "
                        "origem diferentes, indício de termo genérico ou nome de ferramenta "
                        "de IA (ex.: 'Flux', 'The New Black', 'Lucid Origin'), não de misfile real"
                    ),
                    "confianca": confianca,
                })
                continue
            destino = _destino_para(pasta_por_identidade, nome_outra, contexto)
            if destino and destino.resolve() != arquivo.parent.resolve():
                deslocados.append({
                    "arquivo": str(arquivo),
                    "de": str(arquivo),
                    "para": str(destino / arquivo.name),
                    "motivo": motivo,
                    "confianca": confianca,
                    "contexto": contexto,
                })
        alvos_vision = pendentes_vision[: max(0, limite_vision)]
        verificados = len(alvos_vision)
        if alvos_vision:
            semaforo = asyncio.Semaphore(CONCORRENCIA_VISION)

            async def _verificar_um(arquivo: pathlib.Path, contexto: str) -> tuple[pathlib.Path, str, Any]:
                async with semaforo:
                    try:
                        return arquivo, contexto, await _verificar_por_visao(arquivo, nome_estetica, nomes, audit)
                    except (RuntimeError, ValueError, OSError) as erro:
                        return arquivo, contexto, erro

            resultados = await asyncio.gather(
                *(_verificar_um(arquivo, contexto) for arquivo, contexto in alvos_vision)
            )
            for arquivo, contexto, resultado in resultados:
                if isinstance(resultado, Exception):
                    plano["avisos"].append(f"Visão falhou para {arquivo.name}: {resultado}")
                    continue
                nome_outra, confianca, motivo = resultado
                if (
                    nome_outra
                    and normalize_name(nome_outra) != normalize_name(nome_estetica)
                    and confianca >= 0.75
                ):
                    destino = _destino_para(pasta_por_identidade, nome_outra, contexto)
                    if destino and destino.resolve() != arquivo.parent.resolve():
                        deslocados.append({
                            "arquivo": str(arquivo),
                            "de": str(arquivo),
                            "para": str(destino / arquivo.name),
                            "motivo": f"visão: {motivo}",
                            "confianca": confianca,
                            "contexto": contexto,
                        })
        plano["esteticas"].append({
            "pasta": str(pasta),
            "estetica": nome_estetica,
            "candidatos": len(triados),
            "deslocados": deslocados,
            "ambiguos": ambiguos,
            "corrompidos": corrompidos,
            "verificados_por_visao": verificados,
        })
        plano["total_movimentos"] += len(deslocados)
        plano["corrompidos"] += len(corrompidos)
        if on_progresso:
            on_progresso(indice_pasta + 1, total_pastas)
    return plano


def _destino_livre(destino: pathlib.Path) -> pathlib.Path:
    """Nunca sobrescreve: 'nome.png' ocupado vira 'nome (2).png', (3), ..."""
    if not destino.exists():
        return destino
    base, extensao = destino.stem, destino.suffix.lower()
    for sufixo in range(2, 1000):
        alternativa = destino.with_name(f"{base} ({sufixo}){extensao}")
        if not alternativa.exists():
            return alternativa
    raise FileExistsError(f"Sem nome livre para {destino}")


def _registrar_log(pasta_origem: pathlib.Path, eventos: list[dict[str, Any]]) -> None:
    """Anexa ao _move_log.json da pasta de ORIGEM (nunca apaga o histórico)."""
    caminho_log = pasta_origem / LOG_MOVER
    dados: dict[str, Any] = {"pasta": str(pasta_origem), "eventos": []}
    if caminho_log.is_file():
        try:
            dados = json.loads(caminho_log.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            dados = {"pasta": str(pasta_origem), "eventos": [], "aviso": "log anterior ilegível; recriado"}
    eventos_existentes = dados.setdefault("eventos", [])
    eventos_existentes.extend(eventos)
    caminho_log.write_text(json.dumps(dados, ensure_ascii=False, indent=2), encoding="utf-8")


async def aplicar_saneamento(
    root: str | pathlib.Path,
    plano: dict[str, Any] | None = None,
    dry_run: bool = False,
    incluir_final: bool = False,
    usar_vision: bool = False,
    limite_vision: int = 30,
    audit: AuditVisao | None = None,
    limite_esteticas: int | None = None,
    on_progresso: Callable[[int, int], None] | None = None,
    inicio_esteticas: int = 1,
) -> dict[str, Any]:
    """Passo 1 executado: move o que está fora do lugar com rastro completo.

    Cada movimento gera um evento no _move_log.json da pasta de origem com
    origem, destino real (nomes colididos ganham sufixo), motivo, confiança e
    marca de reversão — permitindo desfazer exatamente o que foi feito.
    """
    if plano is None:
        plano = await plano_saneamento(
            root, incluir_final, usar_vision, limite_vision, audit, limite_esteticas, on_progresso, inicio_esteticas
        )
    if dry_run:
        return {"status": "dry_run", "movimentos_previstos": plano["total_movimentos"], "plano": plano}
    movidos: list[dict[str, Any]] = []
    falhas: list[dict[str, Any]] = []
    for entrada_estetica in plano["esteticas"]:
        for item in entrada_estetica["deslocados"]:
            origem = pathlib.Path(item["de"])
            destino = pathlib.Path(item["para"])
            try:
                if not origem.is_file():
                    falhas.append({**item, "erro": "origem não encontrada (já movida?)"})
                    continue
                problema = _arquivo_corrompido(origem)
                if problema:
                    falhas.append({**item, "erro": f"movimento cancelado: {problema}"})
                    continue
                destino.parent.mkdir(parents=True, exist_ok=True)
                alvo_final = _destino_livre(destino)
                shutil.move(str(origem), str(alvo_final))
                evento = {
                    "timestamp": datetime.now().astimezone().isoformat(),
                    "arquivo": origem.name,
                    "de": str(origem),
                    "para": str(alvo_final),
                    "motivo": item.get("motivo", ""),
                    "confianca": item.get("confianca"),
                    "revertido": False,
                }
                _registrar_log(origem.parent, [evento])
                movidos.append({**item, "para": str(alvo_final)})
            except OSError as erro:
                falhas.append({**item, "erro": str(erro)})
    return {"status": "concluido", "movidos": len(movidos), "falhas": falhas, "detalhes": movidos}


async def reverter_saneamento(root: str | pathlib.Path, pasta_especifica: str | None = None) -> dict[str, Any]:
    """Desfaz os movimentos registrados nos _move_log.json (sem apagar nada)."""
    raiz = pathlib.Path(root).expanduser()
    revertidos: list[dict[str, Any]] = []
    falhas: list[dict[str, Any]] = []
    nomes = [pasta_especifica] if pasta_especifica else [pasta.name for pasta in pastas_de_estetica(raiz)]
    for nome in nomes:
        pasta = raiz / nome
        caminho_log = pasta / LOG_MOVER
        if not caminho_log.is_file():
            continue
        try:
            dados = json.loads(caminho_log.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as erro:
            falhas.append({"pasta": str(pasta), "erro": f"log ilegível: {erro}"})
            continue
        novos: list[dict[str, Any]] = []
        for evento in dados.get("eventos") or []:
            if evento.get("revertido"):
                novos.append(evento)
                continue
            posicao_atual = pathlib.Path(evento["para"])
            posicao_original = pathlib.Path(evento["de"])
            try:
                if not posicao_atual.is_file():
                    falhas.append({**evento, "erro": "arquivo já não está no destino do movimento"})
                    novos.append(evento)
                    continue
                alvo_final = _destino_livre(posicao_original)
                shutil.move(str(posicao_atual), str(alvo_final))
                revertidos.append({"de": str(posicao_atual), "para": str(alvo_final)})
                novos.append({**evento, "revertido": True, "revertido_para": str(alvo_final)})
            except OSError as erro:
                falhas.append({**evento, "erro": str(erro)})
                novos.append(evento)
        caminho_log.write_text(
            json.dumps({**dados, "eventos": novos}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return {"status": "concluido", "revertidos": len(revertidos), "falhas": falhas}