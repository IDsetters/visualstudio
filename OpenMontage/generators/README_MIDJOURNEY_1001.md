# Midjourney 1001 Aesthetics Automation

Automates generation of 2 images per aesthetic for the 1001 Aesthetics encyclopedia, starting from aesthetic #50.

## Prerequisites

1. **Python packages**: `playwright`, `pillow`
   ```bash
   pip install playwright pillow
   playwright install chromium
   ```

2. **Midjourney account** logged in via Chrome

3. **Environment variables** in `.env` (or exported):
   - `MIDJOURNEY_PROMPT_SELECTOR` - CSS selector for the prompt input field
   - `MIDJOURNEY_GENERATE_SELECTOR` - CSS selector for the generate/submit button
   - `MIDJOURNEY_DOWNLOAD_SELECTOR` - CSS selector for the download button
   - Optional: `MIDJOURNEY_UPSCALE_SELECTOR`, `MIDJOURNEY_REFERENCE_UPLOAD_SELECTOR`

## Finding Selectors

1. Open Midjourney in Chrome (https://www.midjourney.com/imagine)
2. Right-click the prompt input → Inspect → Copy → Copy selector
3. Repeat for Generate button and Download button
4. Add to `.env`:
   ```env
   MIDJOURNEY_PROMPT_SELECTOR=your_prompt_selector
   MIDJOURNEY_GENERATE_SELECTOR=your_generate_selector
   MIDJOURNEY_DOWNLOAD_SELECTOR=your_download_selector
   ```

## Usage

### Option 1: Use existing Chrome profile (recommended)

1. **Launch Chrome with CDP** (run once, keep open):
   ```cmd
   generators\launch_chrome_cdp.bat
   ```
   - Log into Midjourney in the opened window
   - Keep Chrome open!

2. **Run generation**:
   ```bash
   python -m generators.midjourney_1001_aesthetics --use-cdp --start-from 50
   ```

### Option 2: Use persistent Playwright profile

1. **First login** (one-time setup):
   ```bash
   python -m generators.midjourney_web --login
   ```
   - Logs in manually in the opened Chromium window
   - Saves session to `browser_profiles/midjourney/`

2. **Run generation**:
   ```bash
   python -m generators.midjourney_1001_aesthetics --start-from 50
   ```

## Command Options

| Option | Description |
|--------|-------------|
| `--start-from N` | Starting aesthetic number (default: 50) |
| `--max-aesthetics N` | Limit number of aesthetics to process |
| `--output-dir PATH` | Output directory (default: `output/midjourney_1001/`) |
| `--profile-dir PATH` | Browser profile directory |
| `--headless` / `--no-headless` | Override headless mode |
| `--use-cdp` | Connect to existing Chrome via CDP (port 9222) |
| `--cdp-port N` | CDP port (default: 9222) |
| `--timeout N` | Generation timeout in seconds (default: 600) |
| `--dry-run` | Print prompts without generating |
| `--resume` | Resume from saved state file |
| `--list-only` | List aesthetics without generating |

## Output Structure

```
output/midjourney_1001/
├── N°_050_Anthotype/
│   ├── prompt_1_diegetic_poster.png
│   ├── prompt_1_diegetic_poster_metadata.json
│   ├── prompt_2_past_future.png
│   └── prompt_2_past_future_metadata.json
├── N°_051_Anti-Fashion/
│   └── ...
└── ...
```

## State & Resume

- Progress saved to `midjourney_1001_state.json`
- Use `--resume` to continue after interruption
- State tracks completed/failed generations per aesthetic+prompt

## Prompts Generated

**Prompt 1** (Diegetic Poster):
> `[NAME] aesthetic text in diegetic style: [NAME]. Fashion and fine-art poster photograph...` + color palette

**Prompt 2** (Past→Future Evolution):
> `[NAME] aesthetic outdoors past in the left and future in the right... Full body figure. Walking for the future...` + color palette

Both prompts include the full detailed specifications from the user request and the aesthetic's color palette.

## Troubleshooting

| Issue | Solution |
|-------|----------|
| "Missing required environment variables" | Set the selector variables in `.env` |
| "Could not connect to Chrome on port 9222" | Run `launch_chrome_cdp.bat` first |
| Generation times out | Increase `--timeout` or check Midjourney queue |
| Invalid image downloaded | Check selectors match current Midjourney UI |
| Rate limited | Script waits 5s between generations; increase if needed |

## Example: Process 10 aesthetics in dry-run mode

```bash
python -m generators.midjourney_1001_aesthetics --dry-run --start-from 50 --max-aesthetics 10
```

## Example: Resume interrupted run

```bash
python -m generators.midjourney_1001_aesthetics --resume --use-cdp
```