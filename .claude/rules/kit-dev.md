---
paths:
  - ".claude/hooks/**"
  - "scripts/**"
  - "plugin/**"
  - ".claude-plugin/**"
  - ".claude/settings.json"
  - ".claude/skills/verify-kit/**"
  - ".github/workflows/**"
---

# Khi sửa hook, script, test hay plugin của kit

File này chỉ có ở repo kit, installer không chép sang dự án khác. Rule chung nằm ở bảng trong `CLAUDE.md`.

- Tái hiện lỗi bằng ca test đỏ trước, rồi mới sửa.
- `./scripts/check.sh` chỉ chạy test của hook, audit và plugin khi có thay đổi chưa commit ở file của kit. Đã commit thì chạy `KIT_SELFTEST=1 ./scripts/check.sh`.
- Sửa cách audit đọc lệnh: sửa hay bỏ được cách đọc cũ khi `scripts/test-audit.sh` vẫn xanh, thêm cách đọc mới chỉ khi sửa không được. Đặt `AUDIT_BASE_REF` về commit trước khi sửa để so nhãn.
- Thử hành vi của bash thật thì thay `rm` và `git` bằng `echo` ngay trong văn bản lệnh, chạy trong thư mục tạm không phải repo git, `HOME` trỏ tới thư mục không tồn tại. Không đặt `rm` giả trên PATH.
- Số mục như "4.3 của docs/viec-can-lam.md" trong comment nằm ở `docs/lich-su-viec-da-lam.md`.

| Rule | Thực thi bởi |
|---|---|
| Script của kit không cho `grep -q` đọc stdin từ pipe (pipefail đọc SIGPIPE thành "không khớp") | `scripts/validate-kit.sh` (báo file:dòng, sửa bằng `text_grep` của `lib.sh`) |
| Không dùng `$?` sau một `$(...)` trong cùng lệnh (`assert "… $(cat err)" [ $? -eq 0 ]` luôn pass) | `scripts/validate-kit.sh` (báo file:dòng, sửa bằng `rc=$?` ngay sau lệnh) |
| Không nối một phép kiểm (`[`, `[[`, `test`, `in_range`, `grep`) sau `assert` bằng `&&`, `\|\|` (`assert "…" [ a ] && [ b ]` chỉ kiểm `[ a ]`, `[ b ]` sai cũng không báo) | `scripts/validate-kit.sh` (báo file:dòng, sửa bằng `in_range` hay tách hai assert; ca ND của `scripts/test-install.sh`) |
| Không viết `$tên` dính liền ký tự ngoài ASCII (`$msg…`): bash 3.2 đọc byte đó vào tên biến, `set -u` giết script | `scripts/validate-kit.sh` (báo file:dòng, sửa bằng `${tên}`; ca NE của `scripts/test-install.sh`) |
| Hook của kit đăng ký đúng sự kiện, timeout của guard từ 10 giây trở lên, `permissions.deny` chặn đủ `.env`, `*.pem`, `*.key`, `secrets/` | `scripts/validate-kit.sh` (kiểm `.claude/settings.json`; ca BB của `scripts/test-install.sh`) |
| Kit chạy được trên macOS (`/bin/bash` 3.2, BSD grep, awk BWK) và Git Bash Windows (gawk bỏ `\r` khi đọc, `core.autocrlf=true`) | CI job `portable` trong `.github/workflows/check.yml` (macOS và Windows thật) |
| Cách xoá của Windows mà audit báo thì PowerShell 5.1, 7 và Git Bash thật cũng xoá; đoạn "Cập nhật kit" của docs/04 chạy đúng như viết (trừ bước gọi `check.sh`) | `scripts/test-windows.ps1` (CI job `windows-powershell`; từ chối chạy ngoài GitHub Actions) |
| Hook không cắt chuỗi bằng `tail -c`: bản Rust của coreutils (Ubuntu 25.10 trở lên) có lúc in thừa khi pipe ghi ngắt quãng. Cắt bằng bash, `LC_ALL=C` | Ca "tail -c in thừa" của `scripts/test-hooks.sh` |
| Guard trả lời trong timeout của hook với lệnh dài và lệnh nối dòng dài (quá timeout thì Claude Code cho lệnh chạy mà không hỏi): thay chuỗi trên lệnh dài bằng awk, không dùng `${x//a/b}` (bash 3.2 chậm bậc hai, giữ dấu nháy của chuỗi thay) | `scripts/test-hooks.sh` (lệnh ~190 KiB, có và không có `\` nối dòng, chạy với timeout trong `settings.json`; ca nối dòng chạy thêm với `BASH_COMPAT=42`). ca 1500 và 6000 `cd`, cd xen kẽ, nhiều `git -C`, nhiều `cd ..` qua `hook_limit`; guard có trần độ dài lệnh push, số cd, số lần ghép `git -C`, tổng độ dài các đường đã gom, số đường cần cd, tổng thành phần của chúng và số thư mục thật cần đọc nhánh, quá thì hỏi (4.3 của `docs/lich-su-viec-da-lam.md`) |
| Mẫu guard có tiền tố lệnh (`BX`, `BN`) đắt với grep của macOS: chỉ so trên đoạn của `seg`, khai báo bằng `srule`, không thêm vào `rule` (quét cả lệnh) | Ca `long-*` và ca 70 KB của `scripts/test-hooks.sh` trong job macOS |
| Phần nới lỏng của guard (`PLAIN`) chỉ nhận cú pháp đọc hiểu trọn vẹn, gặp gì khác thì không in gì và guard hỏi như cũ; sửa nó thì thêm ca lách | `scripts/test-hooks.sh` (khối "NỚI LỎNG có chủ ý", phần "Vẫn phải hỏi") |
| Hook và installer gọi Python bằng `-I`: không có nó thì `python -c` nạp `json.py` của thư mục hiện tại, tức chạy mã của repo lạ | Ca `json.py` trong `scripts/test-hooks.sh`, `scripts/test-plugin.sh`, `scripts/test-install.sh` (AZ) |
| Guard chạy quá khoảng 5–6 giây thì hỏi (lần đọc nhánh nào chưa xong ở giây 8 thì bị giết và hỏi, tính theo giây thật dù `SECONDS` đếm ranh giới giây đồng hồ; lần grep quét cd nào chưa xong ở giây 8 cũng bị giết và hỏi, vì một lần grep không ngắt được bằng mốc, để kịp trước timeout 10 giây của hook); `KIT_GUARD_SECS` chỉ hạ ngưỡng, `SECONDS` từ môi trường bị reset | `scripts/test-hooks.sh` (ca ngân sách thời gian T-a..T-l, vòng `KIT_GUARD_SECS=1` trên các ca long-* nặng nhất) |
| Cổng push trên nhánh chính của guard không dựa vào file tạm (here-doc): đĩa đầy vẫn phải hỏi | `scripts/test-hooks.sh` (ca `ulimit -f 0`: `nofile`, `nofile50`) |
| Hook (kể cả `plugin/run-hook.sh`) không dùng here-doc, `<<<`, `<(...)` hay `>(...)` (bash đi qua file tạm hay /dev/fd, đĩa đầy thì guard cho qua hay hook không chạy) | `scripts/validate-kit.sh` (báo file:dòng; ca NB, O của `scripts/test-install.sh`); Stop gate qua plugin khi không tạo được file tạm: ca 6b của `scripts/test-plugin.sh` |
| Sửa phân tích lệnh của audit: lệnh Bash chỉ có nhãn xoá đệ quy được hết nhãn khi bash thật không xoá gì ngoài thư mục tạm/build. Mất nhãn loại khác, lệnh PowerShell, lệnh oracle từ chối (git, tên lệnh hay thư mục cd mà sandbox không biết như `sudo`, `ssh`, `ls &&`) thì ghi vào `NARROWING_OK` kèm lý do | `scripts/test-audit.sh` (so với bản trước trên lệnh fixture, fuzz và lưới khuôn lệnh trong nháy; lệnh mất nhãn chạy bằng bash 5 thật trên Linux, cổng này tự kiểm mỗi lần chạy; máy không chạy được oracle chỉ in số lệnh chưa kiểm) |
| Lệnh mà bash thật xoá ngoài thư mục tạm/build thì mục A phải báo; `ORACLE_FLOOR*` chỉ nâng; `KNOWN_MISSES` ∪ `KNOWN_GAPS` chỉ được giảm | `scripts/test-audit.sh` (một bước oracle: ngữ pháp an toàn + fuzz cố định + lưới heredoc, chạy bằng bash thật, `rm` thay bằng stub trong văn bản lệnh) |
| Đổi trần, ngưỡng thời gian, số lần chặn hay số file của kit thì sửa luôn số đó trong feature map của `verify-kit` | Ca VK của `scripts/test-install.sh` (so số trong map với số trong code; input mẫu phải nằm đúng phía của trần) |
| Phiên có bản chép (cùng uuid ở nhiều file) không được đếm hai lần trong báo cáo audit | `scripts/test-audit.sh` (chạy lại mọi fixture kèm một bản chép đầy đủ, báo cáo phải y hệt) |
