# 🎓 Video Study Studio

Paste a **YouTube** or **Facebook** link (or upload a video / paste a transcript) and get:

- 📑 **Slides** (viewer in the app + downloadable `.pptx`)
- 📝 **Study notes**
- 💡 **Explanation** (beginner friendly)
- ❓ **Interactive quiz** with scoring and explanations
- 🧠 **Mind map**
- ⬇️ One-click Markdown export of everything

Built with **Streamlit** and **Google Gemini Flash**.

## How it works

| Input | What the app does |
|---|---|
| YouTube link | Fetches the transcript. If none is available/blocked, Gemini watches the video from the URL. |
| Facebook link | Downloads the (public) video with `yt-dlp`, uploads it to the Gemini Files API. |
| Upload | Uploads the file to the Gemini Files API. |
| Pasted transcript | Sent straight to Gemini (most reliable option). |

Gemini returns one validated JSON object (slides, notes, quiz, mind map) which the UI renders.

## Run locally

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

export GEMINI_API_KEY="your-key"  # Windows PowerShell: $env:GEMINI_API_KEY="your-key"
streamlit run app.py
```

Get a free key at https://aistudio.google.com/apikey. You can also skip the
environment variable and paste the key in the app sidebar.

### Choosing the model

Default is `gemini-3.7-flash`. Override it with an environment variable or a secret:

```bash
export GEMINI_MODEL="gemini-2.5-flash"
```

If a model name is not found, the app automatically falls back to
`gemini-3.6-flash`, then `gemini-2.5-flash`. Check https://ai.google.dev/gemini-api/docs/models for current names.

## Push to GitHub

```bash
cd your-project-folder            # contains app.py, requirements.txt, README.md
printf ".venv/\n__pycache__/\n.streamlit/secrets.toml\n.env\n" > .gitignore

git init
git add .
git commit -m "Initial commit: Video Study Studio"
git branch -M main
```

Create an empty repo on https://github.com/new (no README/licence), then:

```bash
git remote add origin https://github.com/<your-username>/<repo-name>.git
git push -u origin main
```

> ⚠️ Never commit your API key. `.streamlit/secrets.toml` is in `.gitignore` above.

## Deploy on Streamlit Community Cloud

1. Go to https://share.streamlit.io and sign in with GitHub.
2. Click **Create app** → **Deploy a public app from GitHub**.
3. Pick your repo, branch `main`, main file path `app.py`.
4. Open **Advanced settings** → choose Python 3.11 or 3.12, and paste your secrets:

   ```toml
   GEMINI_API_KEY = "your-key"
   # GEMINI_MODEL = "gemini-3.7-flash"   # optional
   ```
5. Click **Deploy**. Every `git push` to `main` redeploys automatically.

## Gemini errors (500 INTERNAL, 503, 429)

`500 INTERNAL` / `503` are temporary errors on Google's side. The app handles them automatically:
it retries with back-off, then switches from structured output to plain JSON mode, then tries the
fallback models (`gemini-3.6-flash`, `gemini-2.5-flash`). Live progress is shown while it works.
`429` means quota/rate limit (the next model is tried). An invalid API key fails immediately with a clear message.
If a video keeps failing, use the **Paste transcript** tab (smaller, more reliable request) or lower the
number of slides/questions in the sidebar.

## Known limitations

- **Cloud IP blocking:** YouTube and Facebook often block requests from data-centre IPs
  (including Streamlit Cloud). If a link fails, use the **Upload** or **Paste transcript** tab.
  These always work.
- Facebook videos must be **public**; private/login-only videos can't be downloaded.
- Uploads/downloads are capped at 200 MB. Very long videos take longer to process.
- Only download and process content you have the right to use; respect each platform's terms of service.
- Free Gemini tier has rate limits; if you see a quota message, wait a minute.

## Troubleshooting

**`ModuleNotFoundError` / "Could not install required packages" on Streamlit Cloud**
Streamlit installs packages from `requirements.txt`, which must be in the **root** of your GitHub repo,
next to `app.py`, named exactly `requirements.txt` (check with `git ls-files`). Then use
**Manage app → Reboot app**. Python 3.12 is recommended (choose it under *Advanced settings* when creating the app).

As a safety net, if packages are missing at startup `app.py` installs them into a temporary writable folder
(Streamlit Cloud's main environment is read-only). The first load may then take about a minute.
Only `pydantic` and `google-genai` are essential; `python-pptx`, `yt-dlp` and `youtube-transcript-api` are
optional and the app degrades gracefully without them (no `.pptx` button; use Upload / Paste transcript tabs).

## Project files

- `app.py` – the whole app
- `requirements.txt` – dependencies
- `README.md` – this file
