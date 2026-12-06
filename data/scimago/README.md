# Dữ liệu xếp hạng tạp chí SCImago (tuỳ chọn)

Backend có thể gắn hạng quartile (Q1–Q4) của SCImago cho các bài đăng trên **tạp chí** (venue_type = `journal`).
Đây là tính năng tuỳ chọn: không có file thì xếp hạng bị tắt (ghi log một lần), mọi thứ khác vẫn chạy bình thường.
Không dùng LLM, không gọi mạng; chỉ tra cứu theo ISSN-L mà OpenAlex trả về.

## Cách lấy file

1. Vào https://www.scimagojr.com/journalrank.php
2. Chọn năm (nên chọn năm mới nhất), giữ "All subject areas", bấm **Download data**.
3. Đổi tên file thành `scimago_journals.csv` và đặt vào thư mục này (`data/scimago/`).
   - Muốn hiển thị năm xếp hạng (`sjr_year`): đặt năm vào tên file, ví dụ `scimago_journals_2024.csv`,
     rồi đặt biến `SCIMAGO_PATH=data/scimago/scimago_journals_2024.csv`. Không có năm thì `sjr_year` để trống.
4. Khởi động lại backend.

## Định dạng mong đợi

- Phân tách bằng dấu chấm phẩy (`;`), dòng đầu là tiêu đề cột (định dạng xuất mặc định của SCImago).
- Cột bắt buộc: `Issn` (nhiều ISSN phân tách bằng dấu phẩy, không có gạch nối, ví dụ `15424863, 00079235`)
  và `SJR Best Quartile` (`Q1`…`Q4`, hoặc `-` nếu chưa xếp hạng).
- Cột tuỳ chọn: `Title`, `Type` (chỉ dòng `journal` được dùng), `Year`.

## Lưu ý

- File CSV **không được commit** (đã có trong `.gitignore`). Hãy kiểm tra điều khoản sử dụng dữ liệu của SCImago
  trước khi đưa file lên máy chủ deploy.
- Bài không phải tạp chí, hoặc tạp chí không có trong file, được xếp vào nhóm `Unranked`.
