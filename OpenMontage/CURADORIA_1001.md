# Curadoria editorial — 1001 Aesthetics

## Fluxo recomendado

1. Abra `http://127.0.0.1:8081` (instância validada da versão atual) ou a porta configurada no launcher, seção **01. Curadoria & Locus**.
2. Selecione uma faixa inclusiva por nome, por exemplo **Aeropunk → BioTech**.
3. Clique **Prévia da faixa**. Ela é somente leitura e informa pastas ausentes, slots faltantes e conflitos.
4. Execute **Selecionar e organizar em FINAL**. O app lê recursivamente as pastas da estética, incluindo Candidatas, ESCOLHIDAS e a antiga pasta `_FINAL`.
5. Revise a grade da estética. Cada slot aceita de 1 a 3 imagens; mais de 3 é um conflito que precisa ser resolvido antes da aprovação. Todas as variantes aprovadas são publicadas juntas, na mesma página e no respectivo slot.
6. Use **Gerar somente slots faltantes** apenas depois da curadoria. A confirmação mostra o número de chamadas pagas. Não há processamento implícito das 1.001 estéticas.
7. **Converter WebP & Publicar no Notion** exige aprovação, converte cada imagem para WebP de no máximo 2400 px com nome SEO próprio, cria upload `single_part` e insere as imagens nas âncoras editoriais.

## Organização e nomenclatura

- Originais não são movidos nem apagados pela curadoria.
- A pasta de saída é `[NOME DA ESTÉTICA] FINAL`, dentro da pasta da estética.
- Uma pasta antiga como `AEROPUNK_FINAL` é reconhecida e reutilizada, sem renomeação forçada. Você pode selecionar a raiz da biblioteca, a pasta da estética ou diretamente a subpasta `*_FINAL`; todas resolvem os mesmos arquivos.
- A sequência vem sempre de `F:\1001 aesthetics.library\1001aesthetics_taxonomy.txt`, incluindo o arquétipo oficial e o número real de substyles.
- O identificador editorial fica no começo; o descritor SEO vem depois. Exemplo:
  `GENESIS 5 IMG-SENSORY tactile sensory fashion editorial material atmosphere.webp`.
- Nomes de arquivos ajudam a contextualizar a imagem, mas SEO de busca também depende de página, legenda, texto alternativo e conteúdo editorial.

## Geração Google

O modelo padrão atual é `gemini-nano-banana-2.1`. Também há opções Gemini 3.1 Flash Image, Gemini 3 Pro Image e o legado Gemini 2.5 Flash Image. O app chama `client.models.generate_content` com `image_config`, nunca o endpoint Imagen `:predict`. Modelos `imagen-*` são rejeitados antes da rede. Quando as duas variáveis estão presentes, `GEMINI_API_KEY` tem prioridade sobre a chave legada `GOOGLE_API_KEY`; Vertex/service account continua disponível pela configuração explícita.

CLI equivalente:

```powershell
cd E:\IDstudio\OpenMontage
python gerar_lote_gemini.py --start-name "Aeropunk" --end-name "BioTech" --resume
```

Use `--start`/`--end` para números da taxonomia. Arquivos existentes são preservados; conflitos exigem revisão. Paletas e emblemas são referências opcionais localizadas por `PALETTE_DIR` e `EMBLEM_DIR`.

## Segurança operacional

- Nenhuma operação de geração ou publicação é executada pelos testes.
- A prévia não cria pastas.
- Trocas manuais arquivam a imagem anterior em `_substituidas`.
- Cada pasta FINAL contém `_curadoria.json` com origem, auditoria, lacunas e conflitos.
- A publicação evita duplicar slots identificados na legenda do bloco de imagem.
- O Eagle continua sendo a biblioteca visual; a leitura é feita nas pastas monitoradas, sem exigir um plugin adicional.

## Testes

```powershell
cd E:\IDstudio\OpenMontage
python -m pytest tests\test_editorial_pipeline.py tests\test_pipeline_imagens.py tests\tools\test_google_imagen_gemini_backend.py tests\tools\test_google_imagen_multi_output.py -q
```

Os testes são offline e não fazem chamadas pagas nem alteram o Notion.

## Workflow de 3 passos (saneamento → curadoria inteligente → WebP/Notion)

1. **Saneamento global (aba 05):** a triagem lê a taxonomia oficial e detecta arquivos
   cujo nome denuncia outra estética (ex.: `amazonian-...` dentro de Botanical,
   `adinkra-...` dentro de Cabaret) e, opcionalmente, verifica as imagens
   genéricas `hf_*.png` por visão. Nada é apagado: todo movimento é registrado
   no `_move_log.json` da pasta de origem e pode ser revertido pelo botão
   "Reverter". Imagens corrompidas/zero-bytes são apenas reportadas, nunca movidas.
2. **Curadoria editorial inteligente:** reúne raiz + `_ex-FINAL (nao escolhidas)`
   + `_FINAL` e avalia cada candidata contra o prompt editorial oficial de cada
   slot (INTRO, HERO, FORM, ANATOMY, ARCHETYPE, SENSORY, FUNCTION, FRAME, cada
   SUBSTYLE da taxonomia, FASHION, BEAUTY, INTERIOR SPACES e FINAL). No modo
   "substituir", as escolhas anteriores são arquivadas em `_ex-FINAL (nao
   escolhidas)` — nada é apagado. Aceita estética por nome OU número e faixas
   inclusivas (ex.: da 29 até a 1001).
3. **WebP + SEO + Notion:** conversão para WebP (máx. 2400 px, nome SEO) e
   publicação por âncora editorial (`Description`, `Light & Shadow`,
   `Composition`, `Archetype`, `Embodied Resonance`, `Identity Signaling`,
   `Inter-Aesthetic Relations`, cada substyle e `Future Trajectory`), com
   deduplicação por legenda (republicar não duplica), retry em 429/5xx e
   checkpoint de progresso em `_webp_notion/.publicacao_status.json`.

## Provedores de visão (multi-provedor com fallback)

A cadeia é `CURATION_PROVIDERS` no .env (padrão `gemini,ollama,openai_compat`).
Um provedor que falhe por cota, rate limit, auth ou timeout entrega o trabalho
ao próximo e entra em cooldown curto. `GET /curation/provedores` mostra o
status e `POST /curation/testar` roda um PNG 8x8 pela cadeia inteira. O Ollama
detecta automaticamente o primeiro modelo de visão disponível; qualquer
endpoint compatível com OpenAI (NVIDIA NIM, Muse, OpenRouter…) entra por
`OPENAI_COMPAT_BASE_URL` / `OPENAI_COMPAT_API_KEY` / `OPENAI_COMPAT_VISION_MODEL`.

## Launcher (Iniciar_IDstudio.bat)

O launcher usa o Python do `.venv`, libera apenas a porta 8080 (nunca
`taskkill /F /IM python.exe`, que matava Ollama e IDEs), espera o `/health`
responder de verdade antes de abrir a janela do app e, se o servidor não
subir em 45s, abre o `idstudio_server.log` em vez de uma página morta.

