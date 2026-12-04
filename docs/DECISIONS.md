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
