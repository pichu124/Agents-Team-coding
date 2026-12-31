# Việc cần làm

Chỉ ghi việc còn mở. Làm xong việc nào thì xoá việc đó khỏi file này, ngay trong PR của việc đó.

Các số mục cũ (2.4, 2.5, 2.8, 4.3, 4.5, 4.10, 4.11…) mà comment trong code và test nhắc tới nằm ở [lich-su-viec-da-lam.md](lich-su-viec-da-lam.md). Lệnh trong file này đã chạy thử lại ngày 24/12/2026, trừ dòng ghi "chưa thử".

## 1. Chờ bạn quyết định

1. **Có bớt thêm câu hỏi thừa của guard không?** Đã bớt ngày 25/12 (nội dung `git commit -m`, `--dry-run`, nhánh mới từ `main`) và 29/12 (chữ trong nháy của `grep`, `rg`; `cat > x.md <<'EOF'`). Còn các nhóm:
   - chữ nằm trong chuỗi của lệnh khác: `echo "npm publish"`, `gh pr create --body "…"`, `git log --grep="…"`;
   - heredoc ghi ra file có thể chạy (`cat > x.py <<'E'`), từng làm một phiên đứng 2,5 giờ chờ người duyệt; heredoc ra `.md` có lệnh khác ngoài danh sách đi kèm (`make`, `npm test`…);
   - lệnh có chữ push mà tên lệnh đầu là biến: `$EDITOR f && git push`.

   Bớt hỏi là nới lỏng: phải ở commit riêng `guard: NỚI LỎNG …`.
2. **Có hỏi thêm khi `rm -rf "$X"/*` và `rm -rf $X/` không?** Biến trống thì lệnh thành `rm -rf /*`, nhưng cách viết này rất hay gặp nên sẽ hỏi thêm khá nhiều. Hiện guard cho qua hai dạng này, nhưng lại hỏi khi có ngoặc nhọn (`"${X}"/*`, kể cả `"${X:?}"/*` vốn an toàn vì biến trống thì lệnh dừng). Nên thống nhất: hoặc hỏi cả hai dạng, hoặc cho qua `${X:?}`.

## 2. Việc nên làm

- **Rút gọn guard, phần còn lại.** Ngày 28/12 đã gộp mã trùng (bớt 81 dòng). Còn khoảng 88 dòng gộp được ở bộ đếm của vòng cd, ở cách giết grep và git quá giờ, và ở cách đếm byte: rủi ro cao hơn, lợi ít. Không thay các bước đọc dạng lạ bằng "không đọc được thì hỏi": dấu hiệu của chúng (`$X`, `${`, `$(`, `{a,b}`) có trong lệnh hằng ngày nên sẽ hỏi thừa, còn bỏ hẳn thì lệnh đang hỏi lọt qua (đã thử tắt 22 bước).
- **Tách tiếp hai job `hooks` và `install-hooks` trên Windows CI.** Mỗi job mất 104–149 phút (26–30/12) và quyết định thời gian chờ CI. 30/12 nới trần từ 150 lên 240 phút vì hai lần liền bị huỷ. Chia `scripts/test-hooks.sh` làm hai nửa chạy song song thì chờ còn khoảng một nửa. Phải giữ: các nửa cộng lại đủ mọi ca, sàn `scripts/guard-ask-floor` vẫn kiểm trên tổng.

## 3. Chưa kiểm chứng được

- Chạy cả kit trong một phiên Claude Code thật trên macOS.
- Luật `Read(**/.env)` có chặn `apps/web/.env` trong một phiên Claude Code thật không (viết theo tài liệu permissions, chưa thử tay).

## 4. Lỗ đã biết của guard

Đều là cách viết hiếm, chưa có kế hoạch vá. Guard cho qua:

- **Push từ repo đang ở `main` qua một `cd` mà guard không đọc được:** tên lệnh là biến trong nháy kép hay sau phép gán (`X=cd; "$X" M && git push`, `A=1 $X M`, `command -- $X M`, trong nhánh `case`), chữ `cd` trong chuỗi đứng trước cd thật (`echo "cd q"; cd "a b"/../M; git push`), heredoc có dấu kết thúc viết kiểu `$'EOF'`.
- **Lệnh cỡ 190 KB lặp `(Join-Path …)` hàng nghìn lần:** với awk BWK và bash 3.2, guard chạy quá 40 giây, tức quá timeout của hook nên lệnh chạy không hỏi (đo 30/12, có từ trước).
- **Push nhầm repo:** `GIT_DIR` đặt trong file được `source` hay qua tên biến ghép, lệnh tự tạo file `.git` rồi push.
- **Chữ lệnh bị xé sâu:** `git pu{x,{y,s},z}h --force`, `git pu$( (true) )sh --force`, `git pu"$X"sh --force`.
- **Lệnh trong backtick của một chuỗi nháy đơn tới shell theo đường vòng:** `| bash` nằm ở dòng khác với chỗ mở nháy, ghi heredoc ra file rồi chạy file đó, `"bash" -c '…'`, `bash <(echo '…')`.
- **Giá trị `-c` có nháy lồng nhau hay xuống dòng trước `push -f`:** `git -c x='a` ⏎ `b' push -f`, `git -c user.name=$'a b' pu``sh -f`. Dạng `git -c user.name="\"a b\"" "push" -f` bị bỏ sót khi cả lệnh dài hơn 65536 ký tự.

## 5. Lỗ đã biết của audit (mục A)

Audit chỉ báo cáo, không chặn. Danh sách dưới là các nhóm chính, đầy đủ ở mục 2.8 của [lich-su-viec-da-lam.md](lich-su-viec-da-lam.md). Mục A không thấy lệnh xoá trong các dạng:

- **Thay lệnh có ngoặc trong heredoc dữ liệu:** `cat <<EOF` ⏎ `$(echo ')'; rm -rf src)` ⏎ `EOF`, `$(case … esac)`, `$( (true); …)`; `$( (cat <<E) )`; backtick đã thoát trong heredoc đưa vào bash.
- **Giá trị biến:** `D="/tmp/w"/../..`, `((x=1,D=0))`, alias, `x'$D'src` (biến trong nháy đơn).
- **Đường dẫn lạ:** `rm -rf 'x\dist'` trên Linux, `rm -rf /tmp/a '"'`, `rm -r /tmp/a\; echo a`.
- **Lệnh chạy sau:** `trap 'rm -rf src' EXIT`.
- **Đích viết như phép gán:** `rm -rf S=/tmp/y` coi đích `S=/tmp/y` là nằm trong thư mục tạm.
- **Tên lệnh lạ:** `"$HOME/bin/rm"`, `$'\x72m'`, `$'nu' -c`, `find -exec $'rm'`, `| k\sh`.
- **Shell và lệnh bọc hiếm:** `fish -l --command`, `nu --commands`, `ksh2020 -c`, `sudo -u x ksh93 -c`, `ksh -c'…'` viết dính, `A=$(pwd) ksh -c`, `taskset -c 0-7:2`, `timeout 1e3`, `env -S '…'`, `/usr/bin/time -o f`, `watch ksh -c`, `watch -s DIR`, `flock … -c`, `time -- coproc`, `| nu`, `elvish<<'EOF'`.
- **PowerShell:** `Start-Process bash -ArgumentList '-c "…"'`, `wsl 'rm'`, `$r = $s = ksh -c`, `[int]$x = …`, `$x ??= ksh -c`, `Write-Host 'a --% b' ; ri -r …`, `$a.b = …`, launcher có `'` trong đường dẫn, `& '…\ksh93.exe' -c`, `pwsh -c '…'` gọi từ Bash, `… | wsl bash`, `… | C:\Git\bin\bash.exe` (đường trần), `… | . bash`, `iex @'…'@`, `$x | iex`, `iex ('…')`, splat từ `[ordered]@{…}` hay `$script:a`, `$dirs[0].Delete($true)`, `$f = gci src -Recurse; $f | ri`, `'Recurse' = $true` (khoá trong nháy), `pwsh <<'EOF'` với các cách xoá không phải `Remove-Item -Recurse`, `Start-Process cmd -ArgumentList '/c rd …'`, `robocopy rỗng src /MIR` (cố ý không tính: thường là đồng bộ), `& 'Remove-Item' -Recurse src`, chú thích dòng giữa `|` và `& bash`.
