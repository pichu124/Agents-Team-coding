# Việc cần làm

Chỉ ghi việc còn mở. Làm xong việc nào thì xoá việc đó khỏi file này, ngay trong PR của việc đó.

Các số mục cũ (2.4, 2.5, 2.8, 4.3, 4.5, 4.10, 4.11…) mà comment trong code và test nhắc tới nằm ở [lich-su-viec-da-lam.md](lich-su-viec-da-lam.md). Lệnh trong file này đã chạy thử lại ngày 24/12/2026, trừ dòng ghi "chưa thử".

## 1. Chờ bạn quyết định

1. **`git merge` cục bộ khi đang ở `main` có phải hỏi không?** `CLAUDE.md` nói merge vào nhánh chính thì luôn hỏi người, nhưng guard cho qua vì merge cục bộ còn hoàn tác được. Guard chỉ hỏi lúc push.
2. **Lệnh làm mất thay đổi chưa commit có phải hỏi như `git reset --hard` không?** Guard đang cho qua `git checkout -- .`, `git restore .`, `git stash clear`, `git checkout -f <nhánh>`. Hỏi thì an toàn hơn, nhưng agent dùng các lệnh này thường xuyên.
3. **Có bớt các câu hỏi thừa của guard không?** Năm nhóm hay gặp:
   - chữ nằm trong chuỗi: `git commit -m "docs: explain git push --force"`, `grep -r "npm publish" .`;
   - chữ lệnh nguy nằm trong thân heredoc ghi ra file (`cat > x.py <<'E'`), từng làm một phiên đứng 2,5 giờ chờ người duyệt;
   - tạo nhánh mới từ `main` rồi push nhánh đó trong cùng một lệnh;
   - lệnh có `--dry-run`: `npm publish --dry-run`, `git push --dry-run --force`, `kubectl apply --dry-run=client`;
   - lệnh có chữ push mà tên lệnh đầu là biến: `$EDITOR f && git push`.

   Bớt hỏi là nới lỏng: phải ở commit riêng `guard: NỚI LỎNG …`.
4. **Đã quyết ngày 25/12: nới quy tắc "audit không được bớt nhãn so với bản trước".** Quy tắc mới: lệnh Bash được mất nhãn xoá đệ quy khi bash thật không xoá gì ngoài thư mục tạm/build; lệnh mà test không chạy thử được (PowerShell, git) thì phải ghi vào `NARROWING_OK` kèm lý do; lệnh thường gặp không được mất nhãn.

## 2. Việc nên làm

- **Rút gọn guard.** Gộp các trần, bỏ mã trùng, thay việc giải mã dạng lệnh hiếm bằng "không đọc được thì hỏi". Làm sau khi có quyết định 3.
- **Rút gọn audit.** Bỏ các cách đọc lệnh chỉ còn giữ vì quy tắc cũ, theo quy tắc mới ở mục 1.4.
- **Ngưỡng thời gian tuyệt đối trong `scripts/test-audit.sh`** (2.4). Ca nào đỏ oan trên máy chậm thì đổi sang so tỉ lệ.
- **Đối chiếu feature map của skill `verify-kit` với kit định kỳ** (4.5), bằng `/loop` hay `/schedule`. Map từng lệch với trần độ dài của guard mà không ai biết.

## 3. Chưa kiểm chứng được

- Lệnh PowerShell ở đoạn "Cập nhật kit" của docs/04 mục 12 (4.8): cần một lần làm tay trên `C:\vnstock-trial`.
- `git-bash.exe -lc '…'` có chạy thân lệnh không; PowerShell thật và bash 4.x thật cho oracle của audit (2.5). Máy cloud không tải được các bản này.
- Awk BWK bản 20231127: lệnh gán biến 190 KB từng làm guard chạy quá 400 giây (4.10). macOS trên CI đang dùng bản cũ hơn và không bị. macOS đổi awk thì đo lại.
- Chạy cả kit trong một phiên Claude Code thật trên macOS.
- Luật `Read(**/.env)` có chặn `apps/web/.env` trong một phiên Claude Code thật không (viết theo tài liệu permissions, chưa thử tay).

## 4. Lỗ đã biết của guard

Đều là cách viết hiếm, chưa có kế hoạch vá. Guard cho qua:

- **Push từ repo đang ở `main` qua một `cd` mà guard không đọc được:** tên lệnh là biến trong nháy kép hay sau phép gán (`X=cd; "$X" M && git push`, `A=1 $X M`, `command -- $X M`, trong nhánh `case`), chữ `cd` trong chuỗi đứng trước cd thật (`echo "cd q"; cd "a b"/../M; git push`), heredoc có dấu kết thúc viết kiểu `$'EOF'`.
- **Push nhầm repo:** `GIT_DIR` đặt trong file được `source` hay qua tên biến ghép, lệnh tự tạo file `.git` rồi push.
- **Chữ lệnh bị xé sâu:** `git pu{x,{y,s},z}h --force`, `git pu$( (true) )sh --force`, `git pu"$X"sh --force`, `rm -rf ${X:-~}`.
- **Giá trị `-c` có nháy lồng nhau hay xuống dòng trước `push -f`:** `git -c x='a` ⏎ `b' push -f`, `git -c user.name=$'a b' pu``sh -f`. Dạng `git -c user.name="\"a b\"" "push" -f` bị bỏ sót khi cả lệnh dài hơn 65536 ký tự.

## 5. Lỗ đã biết của audit (mục A)

Audit chỉ báo cáo, không chặn. Danh sách dưới là các nhóm chính, đầy đủ ở mục 2.8 của [lich-su-viec-da-lam.md](lich-su-viec-da-lam.md). Mục A không thấy lệnh xoá trong các dạng:

- **Thay lệnh có ngoặc trong heredoc dữ liệu:** `cat <<EOF` ⏎ `$(echo ')'; rm -rf src)` ⏎ `EOF`, `$(case … esac)`, `$( (true); …)`; `$( (cat <<E) )`; backtick đã thoát trong heredoc đưa vào bash.
- **Giá trị biến:** `D="/tmp/w"/../..`, `((x=1,D=0))`, alias, `x'$D'src` (biến trong nháy đơn).
- **Đường dẫn lạ:** `rm -rf 'x\dist'` trên Linux, `rm -rf /tmp/a '"'`, `rm -r /tmp/a\; echo a`.
- **Lệnh chạy sau:** `trap 'rm -rf src' EXIT`.
- **Tên lệnh lạ:** `"$HOME/bin/rm"`, `$'\x72m'`, `$'nu' -c`, `find -exec $'rm'`, `| k\sh`.
- **Shell và lệnh bọc hiếm:** `fish -l --command`, `nu --commands`, `ksh2020 -c`, `sudo -u x ksh93 -c`, `ksh -c'…'` viết dính, `A=$(pwd) ksh -c`, `taskset -c 0-7:2`, `timeout 1e3`, `env -S '…'`, `/usr/bin/time -o f`, `watch ksh -c`, `watch -s DIR`, `flock … -c`, `time -- coproc`, `| nu`, `elvish<<'EOF'`.
- **PowerShell:** `Start-Process bash -ArgumentList '-c "…"'`, `wsl 'rm'`, `$r = $s = ksh -c`, `[int]$x = …`, `$x ??= ksh -c`, `Write-Host 'a --% b' ; ri -r …`, `$a.b = …`, launcher có `'` trong đường dẫn, `& '…\ksh93.exe' -c`, `pwsh -c '…'` gọi từ Bash.
