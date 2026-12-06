# Các quyết định kỹ thuật (backend PaperScout AI)

- **D1.** Trường `screened` (`ScreenedEntry`) chạy song song với `screened_papers` cũ; frontend mới dùng `screened`.
- **D2.** `MIN_ABSTRACT_CHARS = 150`; bài gắn Relevant mà không có abstract bị hạ xuống Possibly Relevant (`ABSTRACT_REQUIRED`),
  áp dụng cho cả agent và baseline; fixture được kéo dài abstract, không nới guard.
- **D3.** `YEAR_IGNORED`: khi người dùng không giới hạn năm thì bỏ `year_from <= 1900` và `year_to >=` năm hiện tại.
- **D4.** Thứ tự `selected`: Relevant > Possibly Relevant; confidence high > medium > low; bài có abstract trước; rồi thứ tự phát hiện.
- **D5.** Baseline dùng JSON mode, rơi về `generate()` khi gặp HTTP 400; lỗi ở lần gửi lại chỉ làm các bài đó thành unscreened.
- **D6.** Chỉ số chính là strict (chỉ Relevant là positive), lenient là phụ; recall tính trong pool.
- **D7.** Gắn nhãn mù: file `to_label` không có nhãn model, file `key` tách riêng.
- **D8.** `verify_clean_clone` dùng số test tối thiểu.
- **D9.** Ban đầu: không merge vào `main` và không deploy trước khi có `run_report_v2` (Render tự deploy từ `main`).
  Cập nhật 2026-12-04: chủ repo quyết định merge `feat/screening-guards` vào `main` và deploy trước; `run_report_v2`
  sẽ được chạy trên bản đã deploy.
- **D10.** Demo: agent và baseline dùng `gemini-3.5-flash-lite`; `gemini-3.6-flash` chỉ dùng cho 1 lần so sánh `narrow_topic`.
- **D11.** Model dự phòng: model chính `gemini-3.5-flash-lite`, dự phòng `gemini-3.5-flash` rồi `gemini-3.1-flash-lite`
  (`GEMINI_FALLBACK_MODELS`). Agent hết quota thì chạy lại từ đầu bằng model kế tiếp (không đổi giữa hội thoại);
  baseline đổi model giữa các lô. Khi chạy đánh giá thì để trống `GEMINI_FALLBACK_MODELS` để giữ D10.

## Chat pipeline (nhánh `feat/chat-pipeline`)

Spec gọi các mục dưới đây là D11–D16. D11 đã dùng cho model dự phòng, nên ở đây đánh số D12–D17.

- **D12.** Mọi thay đổi chỉ là phần thêm vào. `POST /api/research`, `GET /api/runs/{id}` và `GET /api/exports/{id}` giữ nguyên hành vi:
  - Endpoint cũ không chạy pipeline sau nghiên cứu và không có rate limit.
  - Trường kết quả mới đều có giá trị mặc định.
  - CSV chỉ thêm cột ở cuối (`Paper Type`).
  - Pipeline (venues → fulltext → cards → gaps) chỉ chạy cho `POST /api/jobs/research` và cho chat (`/confirm`).
- **D13.** Mỗi role có hội thoại riêng: planner, searcher, extractor, gap_analyst, gap_verifier, paper_chat.
  - Model chỉ được đổi giữa hai hội thoại, không bao giờ đổi giữa một hội thoại. Khi hết quota thì làm lại lời gọi, hoặc cả câu hỏi, bằng model kế tiếp.
  - Thứ tự model của một role: model riêng (`EXTRACT_MODEL`, `GAP_MODEL`) → `GEMINI_MODEL` → `GEMINI_FALLBACK_MODELS`.
  - Hạn mức ngày (`LLM_DAILY_LIMITS`) đếm từng lần gọi HTTP, kể cả retry; ngày tính theo giờ America/Los_Angeles.
- **D14.** Planner hỏi lại tối đa `MAX_CLARIFY_TURNS` lần, sau đó buộc phải đề xuất kế hoạch.
  - Người dùng xác nhận kèm `plan_version` đúng.
  - Kế hoạch chuyển thành `ResearchRequest`: `research_problem` thành `topic`; mục đích và tiêu chí ghép thành `criteria` (tối đa 1000 ký tự).
- **D15.** Thông tin nơi xuất bản chỉ lấy từ OpenAlex, không bao giờ từ LLM.
  - Tên trường đã đối chiếu với help.openalex.org ngày 06/12/2026.
  - Xếp hạng SCImago là file CSV cục bộ, tuỳ chọn, không commit. Chỉ tạp chí được xếp hạng, tra theo ISSN-L.
  - `paper_type` thiếu hoặc sai thì thành `other`, không bao giờ bị từ chối.
- **D16.** Toàn văn mặc định tắt (`FULLTEXT_ENABLED=false`).
  - Lý do: mỗi lần tải tốn khoảng 0,01 USD ngân sách OpenAlex, mà ngân sách miễn phí 1 USD/ngày dùng chung với các lượt tìm.
  - Theo tài liệu, content API chỉ nhận key qua tham số `api_key`. Vì vậy lỗi httpx bị bỏ hẳn (`from None`), logger `httpx` được nâng lên WARNING, và mọi thông báo chỉ giữ mã lỗi.
  - Thẻ tóm tắt: mỗi trường phải có trích dẫn nguyên văn, được code kiểm tra. Không khớp thì `verified=false` và văn bản bị thay bằng câu cố định.
- **D17.** Khoảng trống nghiên cứu luôn kèm câu cảnh báo do code thêm.
  - Kết luận kiểm chứng do code tính: ≥ 2 bài "yes" là `likely_already_studied`; 1 bài "yes" hoặc ≥ 1 bài "partly" là `partially_studied`; còn lại là `not_found_in_openalex`.
  - Lượt kiểm chứng bị trừ ngay khi bắt đầu, kể cả khi thất bại.
  - Chat về bài: tối đa 4 bước và 2 lượt OpenAlex; `source_refs` chỉ giữ bài mà code đã cho model thấy.
  - Giới hạn câu hỏi và lịch sử chat chỉ nằm trong bộ nhớ, nên mất khi server khởi động lại.
