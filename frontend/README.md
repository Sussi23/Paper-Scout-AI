# PaperScout AI: frontend

A chat-first web app for the PaperScout AI backend. It is plain static files: no build step and no Node.

## Run

```bash
cd frontend
python -m http.server 5173
```

Then open <http://localhost:5173>.

## Switch between mock data and the real backend

Edit `config.js`:

```js
export const API_BASE_URL = "https://paper-scout-ai.onrender.com"; // backend URL, no trailing slash
export const USE_MOCK = true;                                     // true = built-in fixtures, false = real API
```

To switch for a single visit without editing the file, add `?mock=0` (real API) or `?mock=1` (mock) to the URL.

**Real backend:** the server only accepts browser requests from origins listed in its `ALLOWED_ORIGINS`
environment variable. Add `http://localhost:5173` there (on Render: Environment → `ALLOWED_ORIGINS`), or the
browser will block every call.

## Mock mode

When `USE_MOCK` is true, a "MOCK DATA" banner is shown and no network calls are made (except fonts and the
Markdown libraries from the CDN). The fixtures follow the JSON examples in `docs/API_CHAT.md`. Values the
document shows only as `…` (titles, authors, abstracts, card text) are clearly marked placeholders such as
`[Bài mẫu W1]`. The first `/health` call waits 3.5 s so you can see the "waking the server" banner.

Typing one of these words in a chat message simulates an error for that message:

| Word | Simulates |
|---|---|
| `/ratelimit` | `RATE_LIMITED` (retry after 30 s) |
| `/quota` | `QUOTA_EXHAUSTED` (reset time shown in Asia/Ho_Chi_Minh) |
| `/llm` | `LLM_UNAVAILABLE` |
| `/expired` | `SESSION_NOT_FOUND` |
| `/network`, `/timeout` | network failure / timeout (with a Retry button) |
| `/mismatch` | the next "Xác nhận" gets `PLAN_VERSION_MISMATCH`, then the new plan is shown |

Mock state lives in `sessionStorage`, so reloading the tab restores the session; closing the tab clears it.
Click "Phiên mới" to start over.

## Files

```
index.html        page shell
styles.css        all styles
config.js         API_BASE_URL and USE_MOCK
js/main.js        entry point
js/api.js         HTTP client (timeouts: chat 60 s, others 30 s)
js/sse.js         job events: EventSource, polling fallback after 2 errors
js/jobmodel.js    turns job events into the progress view model
js/actions.js     user actions and server flows
js/state.js       app state and a small pub/sub
js/i18n.js        every UI string, Vietnamese and English
js/errors.js      ApiError and error code → friendly text
js/mock.js        mock backend
js/ui/*.js        header, chat, plan card, progress, results tabs, paper chat drawer
```
