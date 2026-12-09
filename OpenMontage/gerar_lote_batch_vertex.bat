@echo off
setlocal EnableDelayedExpansion
chcp 65001 >nul
cd /d "E:\IDstudio\OpenMontage"

echo ============================================================
echo GERADOR LOTE - VERTEX AI BATCH PREDICTION (gemini-3.1-flash-image)
echo ============================================================
echo.
echo Requisitos:
echo   1. Criar a chave JSON da service account:
echo      vertexai-imagen-batch@aesthetics-encylopedia.iam.gserviceaccount.com
echo      (IAM e Administracao ^> Contas de servico ^> Chaves)
echo   2. Apontar o caminho da chave no .env:
echo      GOOGLE_APPLICATION_CREDENTIALS=C:\...\sua-chave.json
echo      (ou rodar:  gcloud auth application-default login)
echo   3. BATCH_LOCATION=global  e  Vertex AI + Storage + billing ativos.
echo.
echo Observacao: batch so gera em resolucao 1K (2K/4K nao suportados).
echo.
echo Opcoes:
echo   1 - Testar UMA estetica (fluxo completo: build+submit+poll+download)
echo   2 - Lote completo 050-542 (fluxo completo)
echo   3 - Somente gerar JSONL (build)
echo   4 - Somente enviar job (submit)
echo   5 - Acompanhar job (poll)
echo   6 - Baixar resultado (download)
echo.
set /p escolha="Escolha uma opcao [1-6]: "

if "%escolha%"=="1" (
    set /p num="Numero da estetica (ex: 50): "
    echo.
    echo [TESTE] Rodando estetica !num!...
    python gerar_lote_batch_vertex.py run --test-one !num!
) else if "%escolha%"=="2" (
    echo.
    echo [LOTE COMPLETO] Rodando 050-542...
    python gerar_lote_batch_vertex.py run --start 50 --end 542
) else if "%escolha%"=="3" (
    echo.
    echo [BUILD] Gerando JSONL...
    python gerar_lote_batch_vertex.py build --start 50 --end 542
) else if "%escolha%"=="4" (
    echo.
    echo [SUBMIT] Enviando job...
    python gerar_lote_batch_vertex.py submit
) else if "%escolha%"=="5" (
    echo.
    echo [POLL] Acompanhando job...
    python gerar_lote_batch_vertex.py poll
) else if "%escolha%"=="6" (
    echo.
    echo [DOWNLOAD] Baixando resultado...
    python gerar_lote_batch_vertex.py download
) else (
    echo Opcao invalida.
)

echo.
echo ============================================================
echo Concluido. Pressione qualquer tecla para fechar.
pause >nul