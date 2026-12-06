# API chat pipeline — hướng dẫn cho frontend

Tài liệu này mô tả các endpoint **mới**. Các endpoint cũ (`POST /api/research`, `GET /api/runs/{id}`,
`GET /api/exports/{id}`) vẫn chạy đúng như trước. Kết quả cũ chỉ có thêm trường mới, không trường nào bị đổi hay bị xoá.

- `run_id`, `job_id`, `session_id`: 12 ký tự hex.
- `paper_id`: dạng `W123…`.
- `gap_id`: `G1`–`G3`.
- Lỗi luôn có dạng `{"detail": "...", "code": "..."}`.
- Khi bị giới hạn: HTTP 429, có header `Retry-After` hoặc trường `reset_at`.

## 1. Luồng tổng quát

```
POST /api/chat/sessions                     -> session_id
POST /api/chat/sessions/{sid}/messages      -> trợ lý hỏi lại (question) hoặc đề xuất kế hoạch (plan)
POST /api/chat/sessions/{sid}/confirm       -> job_id  (bắt đầu nghiên cứu)
GET  /api/jobs/{job_id}/events  (SSE)       -> tiến trình trực tiếp; kết thúc bằng event "end"
GET  /api/runs/{run_id}                     -> kết quả đầy đủ: thẻ tóm tắt, nhóm, khoảng trống nghiên cứu
POST /api/runs/{run_id}/gaps/{gap_id}/verify       -> job kiểm chứng một khoảng trống
POST /api/runs/{run_id}/papers/{paper_id}/chat     -> hỏi đáp về một bài
```

Không cần chat cũng có thể chạy job: `POST /api/jobs/research` nhận đúng body của `POST /api/research`, chạy nền, và có đủ thẻ tóm tắt cùng khoảng trống nghiên cứu.

## 2. Phiên chat (lập kế hoạch)

### `POST /api/chat/sessions`
→ `{"session_id": "a1b2c3d4e5f6"}`. Phiên hết hạn sau `SESSION_TTL_MINUTES` (mặc định 120 phút) không hoạt động.

### `POST /api/chat/sessions/{sid}/messages`
Body: `{"text": "Tôi muốn tìm bài về ..."}` (1–2000 ký tự).

```json
{
  "assistant_message": {"role": "assistant", "kind": "question", "content": "Bạn quan tâm cấp học nào?", "created_at": "..."},
  "state": "clarifying",
  "pending_plan": null,
  "plan_version": null
}
```

- `kind` có ba giá trị:
  - `question`: trợ lý hỏi lại (tối đa `MAX_CLARIFY_TURNS` lần).
  - `plan`: `content` là kế hoạch.
  - `text`: thông báo, ví dụ khi model lỗi.
- `state` có các giá trị: `clarifying` → `plan_proposed` → `running` → `done` (hoặc `error`).

Kế hoạch (`pending_plan`) gồm các trường:

| Trường | Kiểu | Ràng buộc |
|---|---|---|
| `research_problem` | string | 3–300 ký tự |
| `purpose` | string | 2–200 ký tự |
| `core_concepts` | string[] | 2–6 phần tử |
| `search_angles` | string[] | 1–4 phần tử |
| `inclusion_criteria`, `exclusion_criteria` | string[] | tối đa 10 phần tử |
| `year_from`, `year_to` | int hoặc null | |
| `num_papers` | int | 1–30 |
| `language` | `"vi"` hoặc `"en"` | |

### `POST /api/chat/sessions/{sid}/confirm`
Body: `{"plan_version": 2, "plan_overrides": {"num_papers": 8}}`. `plan_overrides` là tuỳ chọn, dùng khi người dùng sửa kế hoạch.
→ `{"job_id": "...", "status": "queued", "result_run_id": null}`. Nếu kế hoạch giống hệt một lần trước (có cache), `status` là `done` và có luôn `result_run_id`.

Các mã lỗi:
- `SESSION_NOT_FOUND` (404)
- `NO_PENDING_PLAN` (409)
- `PLAN_VERSION_MISMATCH` (409): kế hoạch đã đổi, cần hiển thị bản mới
- `PLAN_INVALID` (422, kèm `errors`)
- `SESSION_BUSY` (409)
- `RATE_LIMITED` (429)
- `QUOTA_EXHAUSTED` (429, kèm `reset_at`)
- `LLM_UNAVAILABLE` (503)

### `GET /api/chat/sessions/{sid}`
Trả về toàn bộ tin nhắn, `state`, `job_id` và `run_id`; dùng để khôi phục giao diện sau khi tải lại trang. Khi nghiên cứu xong, phiên có thêm một tin nhắn `kind: "result_summary"` (gồm `run_id`, `status`, `message`, `label_counts`).

## 3. Job và tiến trình

### `GET /api/jobs/{job_id}?after=N`
```json
{"job_id": "...", "kind": "chat_research", "status": "running", "stage": "cards",
 "result_run_id": null, "error": null, "events": [...], "next_event_index": 42}
```
- `status` có các giá trị: `queued`, `running`, `done`, `error`.
- Polling: gửi lại `after=next_event_index` để chỉ nhận event mới.

### `GET /api/jobs/{job_id}/events?after=N` (Server-Sent Events)
- Mỗi event có dạng `id: <index>`, `event: <type>`, `data: {"index", "type", "data", "ts"}`.
- Server gửi heartbeat (`: heartbeat`) mỗi 15 giây.
- Event cuối là `event: end`, `data` là trạng thái job.

```js
const es = new EventSource(`${API}/api/jobs/${jobId}/events`);
es.addEventListener("stage", (e) => { const { data } = JSON.parse(e.data); /* data.name, data.status */ });
es.addEventListener("end", (e) => { es.close(); const job = JSON.parse(e.data); /* job.result_run_id */ });
```

Các loại event hữu ích:

| `type` | `data` |
|---|---|
| `stage` | `name`, `status`. `name` là một trong `research`, `fulltext`, `cards`, `gaps`, `venues`, `gap_verify`; `status` là `running`, `done`, `degraded`, `skipped` hoặc `error` |
| `tool_call` / `tool_result` | từng bước của agent tìm kiếm (giống `tool_history`) |
| `llm_call` | `role`, `model`, `latency_ms`, `status` |
| `model_fallback` | đã chuyển sang model dự phòng |
| `gap_verified` | kết quả kiểm chứng khoảng trống (xem mục 5) |
| `job_finished` | `status`, `result_run_id` |

## 4. Kết quả (`GET /api/runs/{run_id}`): các trường mới

**Trong mỗi `selected[i]` và `screened[i]`:**
- `paper_type`: `review`, `method`, `empirical`, `dataset_benchmark` hoặc `other`.
- `ranking`: `{"sjr_quartile": "Q1", "sjr_year": 2024, "sjr_title": "..."}` hoặc `null`.

**Trong `metadata` của mỗi bài** (lấy từ OpenAlex, giá trị có thể là `null`):
- `venue_name`
- `venue_type`: `journal`, `conference`, `repository`, …
- `publisher`
- `issn_l`
- `work_type`
- `is_oa`
- `cited_by_count`
- `has_fulltext`

**`groups`**: danh sách `paper_id` của các bài đã chọn, nhóm theo ba tiêu chí:
```json
{"by_type": {"empirical": ["W1","W3"], "review": ["W2"]},
 "by_venue_type": {"journal": ["W1","W2"], "unknown": ["W3"]},
 "by_quartile": {"Q1": ["W1"], "Unranked": ["W2","W3"]}}
```

**`cards`**: một thẻ cho mỗi bài đã chọn (tối đa 15 thẻ).
- Mỗi thẻ có `paper_id`, `source` (`fulltext`, `abstract` hoặc `none`) và `fallback_reason`.
- Sáu trường nội dung: `problem`, `technique`, `results`, `compared_against`, `data`, `limitations`.
- Mỗi trường nội dung có dạng `{"text", "evidence_quote", "verified"}`:
  - `verified: true`: trích dẫn đã được kiểm tra là có trong bài. Nên hiển thị `evidence_quote` khi người dùng rê chuột vào.
  - `verified: false`: không kiểm chứng được; `text` đã bị thay bằng "Không xác định được từ nguồn".
  - `text: "not_stated"` (khi đó `verified: null`): bài không nói đến. Nên hiển thị "Không đề cập".

**`fulltext_stats`**: `enabled`, `attempted`, `fetched`, `cached`, `fallback`, `reasons` (ví dụ `{"disabled": 6}`).

**`stages`**: `[{"name": "cards", "status": "done", "detail": {...}}, ...]`. Khi một stage là `degraded` hoặc `error`, kết quả vẫn dùng được, chỉ thiếu phần của stage đó.

**`llm_calls_by_role`**: ví dụ `{"searcher": 5, "extractor": 3, "gap_analyst": 1}`.

**`gaps`**: 2–3 khoảng trống nghiên cứu, mỗi khoảng trống có `gap_id`, `title`, `description`, `based_on` (các `paper_id` trong lần chạy), `search_queries` và `verification` (`null` cho đến khi được kiểm chứng).
- **`gaps_disclaimer`**: bắt buộc hiển thị cạnh danh sách khoảng trống.
- **`gap_verifications_used`**: số lượt kiểm chứng đã dùng cho lần chạy này.

CSV export có thêm cột cuối `Paper Type`.

## 5. Kiểm chứng khoảng trống: `POST /api/runs/{run_id}/gaps/{gap_id}/verify`
Không cần body. → `{"job_id": "...", "status": "queued", "result_run_id": null}`. Theo dõi job như mục 3.

Khi job xong, `GET /api/runs/{run_id}` có `gaps[i].verification`:
```json
{"verdict": "partially_studied", "queries": ["...", "..."], "checked": 14,
 "counts": {"yes": 1, "partly": 2, "no": 11},
 "evidence": [{"paper_id": "W…", "title": "…", "year": 2023, "doi": "…", "source_url": "…",
               "judgement": "yes", "reason": "…"}],
 "verified_at": "..."}
```

`verdict` có ba giá trị:

| `verdict` | Gợi ý hiển thị |
|---|---|
| `likely_already_studied` | "Có thể đã được nghiên cứu" |
| `partially_studied` | "Đã có nghiên cứu một phần" |
| `not_found_in_openalex` | "Chưa thấy trên OpenAlex". Không có nghĩa là chắc chắn chưa ai làm. |

- Gọi lại với một khoảng trống đã kiểm chứng: trả về ngay `status: "done"` kèm `verification`, không tốn thêm lượt.
- Mã lỗi:
  - `GAP_VERIFY_LIMIT` (429): đã dùng hết `MAX_GAP_VERIFICATIONS` lượt (mặc định 3) cho lần chạy này
  - `GAP_NOT_FOUND`, `RUN_NOT_FOUND` (404)
  - `RATE_LIMITED` (429)
- Lượt bị trừ ngay khi bắt đầu, kể cả khi job lỗi.

## 6. Hỏi về một bài: `POST /api/runs/{run_id}/papers/{paper_id}/chat`
Body: `{"question": "Kết quả chính là gì?", "session_id": "a1b2c3d4e5f6"}`. `session_id` là tuỳ chọn; nếu không gửi, server tính giới hạn theo IP. Gọi đồng bộ, thường mất 5–30 giây.

```json
{"answer": "…", "source_refs": [{"paper_id": "W…", "title": "…", "year": 2022, "doi": "…",
  "source_url": "…", "in_run": true}],
 "steps": 2, "openalex_calls": 0, "tools_used": ["get_paper_text"],
 "questions_left_paper": 4, "questions_left_run": 19}
```

- Dùng được cho mọi bài trong lần chạy, kể cả bài không được chọn.
- `source_refs` đã được code kiểm tra. `in_run: false` là bài lấy từ OpenAlex (tài liệu tham khảo hoặc bài trích dẫn).
- Server nhớ 4 cặp hỏi-đáp gần nhất theo (phiên, bài) và mất khi server khởi động lại.
- Mã lỗi:
  - `PAPER_QUESTION_LIMIT` (429): đã hỏi `MAX_PAPER_QUESTIONS` câu (mặc định 5) cho bài này trong phiên
  - `RUN_QUESTION_LIMIT` (429): đã hỏi 20 câu cho cả lần chạy
  - `PAPER_NOT_IN_RUN`, `RUN_NOT_FOUND` (404)
  - `LLM_UNAVAILABLE` (503)
  - `QUOTA_EXHAUSTED` (429)

## 7. Endpoint khác
- `GET /health`: có thêm khối `features` gồm `fulltext_enabled`, `rankings_loaded`, `models_by_role`, `max_gap_verifications` và `max_paper_questions`. Dùng để ẩn hoặc hiện các tính năng.
- `GET /api/usage`: số lời gọi model hôm nay theo model và theo role, kèm thời điểm reset.

## 8. Lưu ý
- Server trên Render có thể khởi động lại. Khi đó job, phiên chat và lịch sử hỏi đáp trong bộ nhớ bị mất: API trả `JOB_NOT_FOUND` hoặc `SESSION_NOT_FOUND`, và frontend nên mời người dùng bắt đầu lại.
- Mặc định toàn văn bị tắt (`fulltext_enabled: false`), nên thẻ tóm tắt được làm từ abstract.
