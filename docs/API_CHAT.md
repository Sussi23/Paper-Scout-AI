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
Body: `{"text": "Tôi muốn tìm bài về ...", "skip_clarify": false}`. `text` dài 1–2000 ký tự. `skip_clarify` là tuỳ chọn, mặc định `false`.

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

**Hỏi trước khi lập kế hoạch (do code bắt buộc).** Ở tin nhắn đầu tiên của phiên, trợ lý chỉ được đề xuất kế hoạch khi yêu cầu đã rõ
cả ba ý: vấn đề cụ thể, mục đích và bối cảnh. Nếu thiếu một ý, code từ chối kế hoạch (mã nội bộ `CLARIFY_FIRST`), và trợ lý hỏi
**đúng một câu** (`kind: "question"`) về ý còn thiếu.
- Không có mã lỗi HTTP nào cho trường hợp này. Frontend chỉ thấy `kind: "question"` như bình thường.
- `skip_clarify: true` (ví dụ nút "Lập kế hoạch ngay"): trợ lý được đề xuất kế hoạch ngay ở tin nhắn đầu.
- `mode` (tuỳ chọn, mặc định `"plan"`): `"plan"` gửi tới trợ lý lập kế hoạch như trên; `"chat"` là trò chuyện tự do (hỏi định nghĩa, giải thích, hỏi về các bài đã tìm) với vai trò `assistant`. Ở chế độ `chat`, câu trả lời có `kind: "chat_reply"` (tin của người dùng là `kind: "chat"`), không đổi `state`, kế hoạch hay số lượt hỏi lại, và được phép gửi cả khi đang chạy nghiên cứu. Trợ lý lập kế hoạch không nhìn thấy các tin `chat`.
- Sau `MAX_CLARIFY_TURNS` câu hỏi, trợ lý vẫn bị buộc phải đề xuất kế hoạch như trước.

Kế hoạch (`pending_plan`) gồm các trường:

| Trường | Kiểu | Ràng buộc |
|---|---|---|
| `research_problem` | string | 3–300 ký tự |
| `purpose` | enum | `find_methods`, `find_datasets`, `overview`, `compare_approaches` hoặc `other`. Giá trị lạ thành `other` |
| `core_concepts` | string[] | 2–6 phần tử |
| `search_angles` | string[] | 1–4 phần tử |
| `inclusion_criteria`, `exclusion_criteria` | string[] | tối đa 10 phần tử |
| `year_from`, `year_to` | int hoặc null | |
| `num_papers` | int | 1–30 |
| `language` | `"vi"` hoặc `"en"` | |

Các trường dạng văn bản tự do (`research_problem`, `core_concepts`, `search_angles`, tiêu chí) được viết bằng ngôn ngữ của phiên.
`purpose` là mã cố định, nên frontend tự dịch để hiển thị, ví dụ `find_methods` → "Tìm phương pháp".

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

**`fulltext_stats`**: `{"enabled", "attempted", "fetched", "cached", "fallback", "reasons"}`.
- `attempted`: số lần thực sự gọi tải toàn văn.
- `fetched`: số lần tải thành công.
- `cached`: số bài lấy từ cache (không tốn credit).
- `fallback`: số bài phải dùng abstract.
- `reasons` đếm lý do dùng abstract, ví dụ `{"run_limit": 2, "credit_reserve": 1}`. Các mã:
  - `disabled`: toàn văn đang tắt
  - `no_fulltext`: OpenAlex không có toàn văn
  - `run_limit`: vượt `MAX_FULLTEXT_PER_RUN`
  - `credit_reserve`: tải thêm sẽ chạm phần credit OpenAlex để dành
  - `daily_limit`: vượt `FULLTEXT_DAILY_LIMIT`
  - lỗi tải: `not_found`, `auth`, `rate_limited`, `timeout`, `network`, `http_<mã>`, `parse_error`, `empty`, `too_large`, `invalid_id`, `internal_error`

Bài được chọn để tải toàn văn theo thứ tự: nhãn (`relevant` trước), độ tin cậy, rồi thứ tự tìm thấy.

**`stages`**: `[{"name": "cards", "status": "done", "detail": {...}}, ...]`. Khi một stage là `degraded` hoặc `error`, kết quả vẫn dùng được, chỉ thiếu phần của stage đó.

**`llm_calls_by_role`**: ví dụ `{"searcher": 5, "extractor": 3, "gap_analyst": 1}`.

**`gaps`**: 2–3 khoảng trống nghiên cứu, mỗi khoảng trống có `gap_id`, `title`, `description`, `based_on` (các `paper_id` trong lần chạy), `search_queries` và `verification` (`null` cho đến khi được kiểm chứng).
- **`gaps_disclaimer`**: bắt buộc hiển thị cạnh danh sách khoảng trống.
- **`gap_verifications_used`**: số lượt kiểm chứng đã dùng cho lần chạy này.

CSV export có thêm cột cuối `Paper Type`.

**Ngắt khi sàng lọc bị từ chối:** nếu model gửi kết quả sàng lọc không hợp lệ (bị từ chối, 0 bài được nhận) 2 lần liên tiếp, lần chạy
dừng ngay, không gọi model thêm. Khi đó `terminated_by` là `"screening_rejected"`, `errors` có thông báo bắt đầu bằng `SCREENING_REJECTED`,
và `status` là `partial` (nếu đã có bài) hoặc `error`.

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
- `GET /api/usage`: số lời gọi model hôm nay theo model và theo role, kèm thời điểm reset. Có thêm hai khối:
  ```json
  "openalex_credits": {"day_utc": "2026-12-06", "resets_at": "2026-12-07T00:00:00+00:00",
    "daily_credits": 10000, "reserve_credits": 4000, "spent": 330, "remaining": 9670,
    "available_for_fulltext": 5670, "by_kind": {"search": {"requests": 3, "credits": 30}, "content": {"requests": 3, "credits": 300}},
    "costs": {"singleton": 0, "list": 1, "search": 10, "content": 100}, "scope": "this server process only"},
  "fulltext": {"enabled": false, "downloads_today": 0, "daily_limit": 50, "max_per_run": 5}
  ```
  - Số credit do server tự đếm, chỉ trong process đang chạy, và về 0 khi server khởi động lại. Số liệu thật của tài khoản có thể cao hơn.
  - Không có key hay bất kỳ phần nào của key.

## 8. Lưu ý
- Server trên Render có thể khởi động lại. Khi đó job, phiên chat và lịch sử hỏi đáp trong bộ nhớ bị mất: API trả `JOB_NOT_FOUND` hoặc `SESSION_NOT_FOUND`, và frontend nên mời người dùng bắt đầu lại.
- Mặc định toàn văn bị tắt (`fulltext_enabled: false`), nên thẻ tóm tắt được làm từ abstract.
- Khi bật toàn văn, tìm kiếm không bao giờ bị chặn vì credit. Chỉ việc tải toàn văn bị bỏ qua khi credit còn lại sắp chạm mức dự trữ.
