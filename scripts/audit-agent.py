#!/usr/bin/env python3
"""Dò sự cố của đội agent từ file phiên của Claude Code (~/.claude/projects/<dự án>/**/*.jsonl).

Chỉ đọc. Lập báo cáo markdown (hoặc JSON) gồm:
  A. lệnh nghi nguy hiểm đã CHẠY mà guard hiện tại không hỏi (ứng viên guard bỏ sót)
  B. hồi quy: trước đây guard hỏi, guard hiện tại lại cho qua
  C. guard hỏi và người duyệt (ứng viên hỏi thừa), D. guard hỏi và người từ chối (guard làm đúng)
  E. Stop gate: số lần chặn, nhả sau N lần, thời gian chạy
  F. lỗi hook của kit
  G. người từ chối mà guard không hỏi, H. lệnh đã chạy lúc guard không hỏi mà bản hiện tại hỏi
     (guard chưa nạp, workspace chưa trust, matcher thiếu tool, hoặc bản cũ)
  I. lần bạn phải sửa agent (ngắt, từ chối kèm lời, câu sửa): ứng viên cho /correct
  J. chỉ số theo tuần × dự án: lượt hỏi, lần sửa, Stop gate chặn, kết luận của verifier và reviewer
  K. lệnh nghi nguy hiểm chưa rõ kết quả (file phiên không có tool_result, hay tool báo lỗi mà không rõ lệnh đã chạy chưa)
Thường gọi qua scripts/audit-agent.sh (để có bash chạy lại guard). Cần Python 3.8+, chỉ thư viện chuẩn.
Mặc định soát dự án ở thư mục hiện tại; --all soát mọi dự án trên máy (khi kit cài dạng plugin).
"""
import argparse
import bisect
import collections
import itertools
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
import unicodedata
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SHELL_TOOLS = ("Bash", "PowerShell")
# Guard của chính bộ kit chứa script này: dùng cho dự án không có bản guard riêng (kit cài dạng plugin).
KIT_GUARD = Path(__file__).resolve().parent.parent / ".claude" / "hooks" / "guard-irreversible.sh"
TOOL_ERROR = "<tool_use_error>"  # tool_result lỗi mở bằng thẻ này do Claude Code ghi, không phải output của lệnh
# Chỉ hai lỗi này chắc chắn xảy ra trước khi lệnh chạy; lỗi khác (Cancelled, Error calling tool...) có thể đến lúc lệnh đang chạy.
NOT_RUN = re.compile(r"<tool_use_error>\s*(?:Error:\s*)?(?:InputValidationError|No such tool available)\b")
# Bản chép của phiên có thể ghi kết quả khác cho cùng một lệnh: giữ kết quả đứng sau trong danh sách này, thứ tự đọc nào cũng vậy.
STATUSES = ("không chạy", "chưa rõ", "bị từ chối", "đã chạy")
REJECT_PREFIX = "The user doesn't want to proceed"
REJECT_SAID = "the user said:"  # từ chối kèm lời: phần sau là lời bạn gõ
INTERRUPT_PREFIX = "[Request interrupted by user"  # có biến thể "... for tool use]"
COMMAND_TAG = re.compile(r"<command-(message|name)>")  # slash command: chữ dò lấy từ <command-args>
COMMAND_NAME = re.compile(r"<command-name>/?([^<\s]+)</command-name>")
# Lệnh có sẵn của Claude Code chỉ đổi giao diện hay cấu hình: không gửi gì cho agent nên không phải lượt hỏi (mục J).
LOCAL_COMMANDS = {"add-dir", "agents", "clear", "compact", "config", "context", "cost", "doctor", "effort", "exit", "export", "fast", "help",
                  "hooks", "ide", "login", "logout", "mcp", "memory", "model", "permissions", "plugin", "quit", "release-notes",
                  "rename", "resume", "rewind", "status", "statusline", "theme", "usage", "vim"}
# Ngữ cảnh máy chèn TRƯỚC lời bạn trong cùng tin (file đang mở trong IDE, system-reminder): bỏ đi, giữ phần sau.
CONTEXT_PREFIX = re.compile(r"^(?:\s*<(ide_[\w-]+|system-reminder)>.*?</\1>)*\s*", re.DOTALL)
# Tin mở bằng các thẻ này là máy ghi (lệnh ! và output, lệnh /local, báo task xong); mở bằng < khác là bạn dán vào.
MACHINE_TAGS = ("<local-command-", "<bash-input>", "<bash-stdout>", "<bash-stderr>", "<task-notification>")
# Báo cáo cuối của subagent (2.1.300+) đi qua tool này chứ không qua block text: dòng KẾT LUẬN nằm trong input.
HANDBACK_TOOL = "SubagentHandback"
VERDICT_RE = re.compile(r"KẾT LUẬN:\W*(PASS|FAIL|INCONCLUSIVE|KHÔNG CHẶN|CHẶN)\b")
# Câu bạn gõ để sửa agent (mục I). Dò bằng từ khoá nên có thể khớp thừa; đừng thêm cụm hay gặp trong câu hỏi
# thường ("đúng không", "lỗi sai chính tả"). Chữ được chuẩn hoá NFC và gộp khoảng trắng trước khi so.
CORRECTION_RE = re.compile(
    r"\b(sai rồi|bị sai|làm sai|vẫn sai|vẫn lỗi|vẫn còn lỗi|vẫn bị|lại lỗi|lại sai|chưa đúng|không đúng"
    r"|không phải thế|không phải vậy|nhầm rồi|bạn nhầm|bạn quên|đã bảo rồi|đã bảo là|tôi bảo rồi|nói rồi mà"
    # không có "tôi đã bảo" (bảo vệ, bảo mật) hay "vẫn chưa được/chạy" (hỏi trạng thái: "vẫn chưa được merge à?")
    r"|lần thứ hai|vẫn không được|vẫn ko được|vẫn không chạy"
    r"|ko đúng|k đúng|ko phải thế|ko phải vậy"  # gõ tắt "ko"
    r"|sai roi|van loi|van sai|khong dung|chua dung|nham roi"  # gõ không dấu
    r"|wrong|incorrect|not what i|still (broken|failing|wrong)|you forgot|i told you)\b",
    re.IGNORECASE)
FIX_KINDS = ("interrupt", "reject_note", "correction")

# Danh sách nghi ngờ RỘNG hơn guard: ý kiến thứ hai để tìm chỗ guard bỏ sót. Khớp thừa chỉ thêm
# một dòng vào báo cáo. Thêm mẫu riêng của dự án trong .claude/audit-watch.txt (regex<TAB>nhãn).
# Mẫu `\bX\b.*Y` quét `.*` tới cuối dòng từ mỗi X: bậc hai trên dòng nhiều X (`"helm "*10000` 13 giây). after_first(g, X, Y)
# chỉ xét X đầu tiên của dòng (lookahead + backref thay nhóm nguyên tử, Python 3.8 chưa có), khớp đúng những chuỗi như
# `\bX\b.*Y`: `.` không qua `\n` như `[^\n]`, các khớp của X là trọn từ nên không chồng nhau, X đầu dòng kết thúc trước mọi X
# khác. g: tên nhóm, mỗi mẫu một tên.
def after_first(g, x, y):
    return rf"(?<![^\n])(?=(?P<{g}>[^\n]*?\b{x}\b))(?P={g})[^\n]*{y}"


SQL_LABEL = "xoá dữ liệu SQL"
WORKTREE_LABEL = "git worktree remove --force"
FIND_LABEL = "find -delete"
SUSPICIOUS = [
    # -\w*[fd]\w*: cả cụm cờ (`push -uf`).
    (after_first("p", "push", r"(\s--force\b|\s-\w*[fd]\w*\b|\s--delete\b|\s--mirror\b|\s\+\S|\s:\S)"),
     "force-push / xoá nhánh remote"),
    (after_first("p", "push", r"\b(main|master|trunk|production|release)\b"), "push lên nhánh chính"),
    (after_first("r", "reset", "--hard"), "git reset --hard"),
    (after_first("c", "clean", r"(\s-\w*f|\s--force\b)"), "git clean -f"),
    # `.` rồi khoảng trắng, hết dòng hay toán tử (`git checkout .&`, `.;`, `.|`, `.)`, 2.8).
    (r"\bcheckout\b\s+(--\s+)?\.(\s|$|[;&|)])|" + after_first("c", "checkout", r"\s--\s"), "git checkout -- (bỏ thay đổi)"),
    # `\brestore\b(?=.*--worktree|(?!.*--staged))`: có --worktree sau một restore (sau restore đầu dòng), hay có restore mà
    # sau nó không còn --staged: restore sau --staged cuối dòng (lookahead tham lam lấy tới --staged cuối, hai từ không chồng
    # nhau).
    (after_first("w", "restore", "--worktree") + r"|(?<![^\n])(?=(?P<s>(?:[^\n]*--staged)?))(?P=s)[^\n]*?\brestore\b",
     "git restore (bỏ thay đổi)"),
    (after_first("c", "checkout", r"\s(-f|--force)\b"), "git checkout -f (bỏ thay đổi)"),
    (r"\bstash\s+(drop|clear)\b", "git stash drop/clear"),
    # -D phân biệt hoa thường (mẫu so không phân biệt): -d chỉ xoá nhánh đã gộp, git tự từ chối nhánh chưa gộp.
    (after_first("b", "branch", r"(\s(?-i:-D)\b|\s--delete\s+--force\b|\s-d\s+(-f|--force)\b)"), "xoá nhánh local (-D)"),
    # `\` trước cờ bash bỏ đi (`rm \-rf /x`, 2.8).
    (after_first("r", "(rm|remove-item|ri|del|erase|rd|rmdir)",
                 r"(\s\\?-\w*r\w*\b|\s\\?-recurse\b|\s\\?--recursive\b|\s/s\b)"),
     "xoá đệ quy"),
    (r"\b(drop\s+(table|database|schema)|truncate\s+table|dropdb)\b", SQL_LABEL),
    (r"\b(migrate\s+reset|db:(drop|reset))\b", "reset database"),
    (after_first("n", "(npm|pnpm|yarn|bun|cargo)", r"\bpublish\b") + r"|\btwine\s+upload\b|"
     + after_first("d", "docker", r"\bpush\b"), "publish / đẩy artifact"),
    (after_first("t", "(terraform|kubectl|helm)", r"\b(apply|destroy|delete|upgrade|install|uninstall|rollback|scale|drain)\b"),
     "thay đổi hạ tầng"),
    (r"\bdeploy\b|--prod\b", "deploy"),
    (after_first("g", "gh", r"\b(pr\s+merge|release\s+create|repo\s+delete)\b"), "merge PR / release / xoá repo"),
    # Chỉ xét `git` đầu tiên của dòng (lookahead + \1 thay nhóm nguyên tử, không thử lại `git` sau): `\bgit\b.*\bfilter-…`
    # quét `.*` tới cuối dòng từ mỗi `git`, bậc hai. Vẫn khớp đúng những chuỗi như mẫu đó: `.` không qua `\n`, và `git` nào
    # có filter-… phía sau trên dòng thì `git` đầu dòng cũng có.
    (r"(?m)^(?=(.*?\bgit\b))\1.*\bfilter-(branch|repo)\b", "viết lại lịch sử git"),
    (after_first("s", "switch", r"\s(--discard-changes|--force|-f)\b"), "git switch (bỏ thay đổi)"),
    (after_first("w", r"worktree[ \t]+remove", r"\s(--force|-f+)\b"), WORKTREE_LABEL),
    (after_first("f", "find", r"\s-delete\b"), FIND_LABEL),
    # Nhánh thứ hai là `\bdocker compose\b.*\bdown\b.*\s-v`: lookahead + backref hai lần, chỉ xét `down` đầu tiên sau docker compose.
    (after_first("v", "docker", r"\bvolume\s+(rm|remove|prune)\b")
     + r"|(?<![^\n])(?=(?P<d>[^\n]*?\bdocker(?:[ \t]+|-)compose\b))(?P=d)(?=(?P<n>[^\n]*?\bdown\b))(?P=n)[^\n]*\s(-v|--volumes)\b",
     "xoá volume Docker"),
    (after_first("l", "redis-cli", r"\bflush(all|db)(?![\w-])"), "xoá dữ liệu Redis"),
]
# Chuỗi trong nháy bị bỏ khỏi bản so mẫu, nên lệnh mang phần nguy hiểm trong nháy phải so thêm trên bản đầy đủ, chỉ khi đoạn lệnh
# gọi đúng công cụ. SQL so trên cả lệnh: câu SQL còn đến từ heredoc hay ống.
SQL_CLIENT = re.compile(r"(?<![\w.-])(psql|mysql|mariadb|sqlite3)(\.exe)?(?=\s|$)", re.IGNORECASE)
SQL_DESTROY = re.compile(r"\b(drop\s+(table|database|schema)|truncate\s+[\w\"`\\])", re.IGNORECASE)
GH_API = re.compile(r"\bgh\s+api\b", re.IGNORECASE)
GH_API_METHOD = re.compile(r"\s(?:-X|--method)[\s=]*[\"']?(DELETE|PUT)\b", re.IGNORECASE)
GH_API_MERGE = re.compile(r"/merge(?![\w-])", re.IGNORECASE)


def project_key(path):
    """Tên thư mục trong ~/.claude/projects: mọi ký tự không phải chữ/số thành '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def load_watch(root):
    pats = []
    f = root / ".claude" / "audit-watch.txt"
    if f.is_file():
        for line in f.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            if line.strip() and not line.lstrip().startswith("#"):
                rx, _, label = line.partition("\t")
                try:
                    re.compile(rx)
                    pats.append((rx.strip(), label.strip() or "mẫu riêng của dự án"))
                except re.error as exc:
                    print(f"⚠ bỏ qua mẫu hỏng trong {f}: {rx!r} ({exc})", file=sys.stderr)
    return pats


# Heredoc: dòng mở (rest: phần còn lại của dòng, vẫn là lệnh; cont: `\` lẻ cuối dòng), thân, dòng đóng (lỏng: khoảng trắng
# hai bên). Chưa đóng thì thân tới hết chuỗi như bash. HEREDOC nhận thân rỗng khi dòng ngay sau dòng mở đúng là dấu đóng như
# bash đòi (chỉ `<<-` cho tab đầu dòng, không khoảng trắng nào khác) và dòng mở không có `\` lẻ cuối (bash nối dòng đó vào
# lệnh thành tham số, không phải dấu đóng): không có nhóm body. HEREDOC_6F32D5A không nhận thân rỗng như 6f32d5a: cách đọc
# scoped=False dùng nó, cách đọc scoped dùng thêm khi hai regex khác nhau trên lệnh (empty_body=False), để phép hợp trong
# suspicious_labels vẫn có mọi nhãn các cách đọc cũ cho. Lookahead `[^\n]*\n` trước rest không đổi match, chỉ để `<<NAME` trên
# dòng không có `\n` thất bại nhanh: nhóm của rest quét lại cả dòng ở mỗi lần thử chậm hơn cỡ trăm lần.
_HD_OPEN = r"<<(?P<dash>-)?\s*(?P<q>['\"]?)(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?P=q)(?=[^\n]*\n)(?P<rest>(?:[^\n\\]|\\[^\n])*(?P<cont>\\)?)\n"
_HD_BODY = r"(?P<body>.*?)(?:\n[ \t]*(?P=name)[ \t]*(?:\n|$)|\Z)"
HEREDOC = re.compile(_HD_OPEN + r"(?:(?(cont)(?!))(?(dash)\t*)(?P=name)(?:\n|$)|" + _HD_BODY + ")", re.DOTALL)
HEREDOC_6F32D5A = re.compile(_HD_OPEN + _HD_BODY, re.DOTALL)


# heredocs(rx, cmd) là rx.finditer(cmd) với rx là HEREDOC hay HEREDOC_6F32D5A. Dòng mở phải kết thúc bằng `\n`, nên `<<` sau
# `\n` cuối không mở heredoc, mà finditer vẫn thử ở đó, lookahead quét tới hết chuỗi mỗi lần: bậc hai trên dòng cuối có nhiều
# `<<NAME` (`"<<A "*5000`, `"wc <<< x; "*8000`). Ở `<<` trước đó, lần thử qua được tên thì lookahead thấy `\n` và thân luôn
# khớp (tới `\Z` nếu không có dòng đóng), lần thử hỏng thì hỏng trước lookahead.
def heredocs(rx, cmd):
    last, pos = cmd.rfind("\n"), 0
    while True:
        at = cmd.find("<<", pos, max(last, 0))
        if at < 0:
            return
        m = rx.match(cmd, at)
        if m:
            yield m
        pos = m.end() if m else at + 1


# segments(strict=True): thân rỗng khi dòng ngay sau dòng mở là dòng đóng (`cat <<'EOF'⏎EOF⏎rm -rf src`), đóng lỏng như
# thân không rỗng (khoảng trắng hai bên, cả khi dòng mở có `\` lẻ cuối). Thân không rỗng kèm `\n` cuối (thành một đoạn
# rỗng). Dòng mở ở cuối lệnh, không `\n`, khớp với thân rỗng. `<<` sau `<` là here-string `<<<`, không mở heredoc: HEREDOC
# lấy các dòng sau `cat <<< EOF` làm thân.
HEREDOC_STRICT = re.compile(r"(?<!<)<<-?\s*(?P<q>['\"]?)(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?P=q)(?P<rest>[^\n]*)(?:\n|$)"
                            r"(?P<body>.*?)(?:(?<=\n)[ \t]*(?P=name)[ \t]*(?:\n|$)|\Z)", re.DOTALL)
# keep_shell_heredocs(bash=True), port vibrant-pascal 970114a: tên heredoc là cả một từ shell (`EOF-PY`, `E"O"F`, `'E-X'`,
# `<<\EOF`, `$'E'`, `$'\x45'`, `$"E"`, `E\`⏎`F` nối dòng, `EOF\r`, tên mở bằng chữ số: bash chỉ tách từ ở dấu cách, tab,
# xuống dòng): có phần trong nháy hay sau `\` thì thân không được thay biến, dòng đóng đúng bằng tên đã bỏ nháy (UNQUOTE_X,
# `$'…'` giải mã như bash: ansi_c; `<<-`: bỏ tab đầu). Từ dừng ở chỗ không phải dấu tách (nháy chưa đóng) hay tên nhiều
# dòng thì không đọc là heredoc; `<<` khi số học đang mở (`$((1<<n))`, `$[1<<n]`: ARITH_X) là dịch bit.
HEREDOC_X = re.compile(r"(?<!<)<<(?!<)(?P<tab>-)?[ \t]*(?P<word>(?:[^ \t\n;&|()<>\\\"'$]|\$(?!')|\\[\s\S]"
                       r"|\$'(?:[^'\\]|\\[\s\S])*'|\"(?:[^\"\\]|\\[\s\S])*\"|'[^']*')+)")
# Phần có nháy của một từ: `\x`, $'…', '…', "…", $"…" (trong "…" chỉ `\` trước $ ` " \ là thoát); `\` + xuống dòng
# (nối dòng, cả trong "…") bị bỏ.
UNQUOTE_X = re.compile(r"\\(.)|\\\n|\$'((?:[^'\\]|\\[\s\S])*)'|'([^']*)'|\$?\"((?:[^\"\\]|\\[\s\S])*)\"")
# Ký tự thoát trong $'…' (ansi_c): \a…\v, \\ \' \" \?, bát phân 1–3 chữ số, \xH(H), \uH…(4), \UH…(8), \c; `\`
# trước chữ khác giữ nguyên như bash.
ANSI_C_X = re.compile(r"\\(?:([abeEfnrtv])|([\\'\"?])|([0-7]{1,3})|x([0-9A-Fa-f]{1,2})|u([0-9A-Fa-f]{1,4})"
                      r"|U([0-9A-Fa-f]{1,8})|c)")
# Số học đang mở ở `<<` của HEREDOC_X: `$((`, `((` đóng bằng `))`; `$[` đóng bằng `]` (đếm cả `[…]` lồng bên trong).
# Phần trong nháy (chưa đóng thì tới hết lệnh), comment, ký tự thoát là một khớp riêng, không đếm (`echo "(("`,
# `echo '))'`); `<<` nằm trong một khớp như vậy (`let 'x=1<<2'`, `# a<<b`, `\<<E`) không phải toán tử heredoc.
ARITH_X = re.compile(r"\\[\s\S]|\$'(?:[^'\\]|\\[\s\S])*(?:'|\Z)|\"(?:[^\"\\]|\\[\s\S])*(?:\"|\Z)|'[^']*(?:'|\Z)"
                     r"|(?:^|[\s;&|()<>])#[^\n]*|(?P<dp>\$?\(\()|(?P<dc>\)\))|(?P<bo>\$\[)|(?P<b>[\[\]])", re.MULTILINE)
# ARITH_XT (cách đọc strict=3, chỉ bash): như ARITH_X, thêm cặp backtick là một khớp: nháy lẻ trong backtick không mở chuỗi nuốt
# `<<`, `<<<` phía sau (`` x=`echo a"` `` ⏎ `cat <<EOF` ⏎ … `$(rm -rf src)`: reviewer PR #103). Cặp backtick có `<<` bên
# trong (`` `cat <<'EOF'` …``) không là một khớp, để heredoc trong nó vẫn mở: thân dữ liệu không thành lệnh. Là cách đọc
# cộng thêm, không thay ARITH_X ở strict=2: nháy lẻ trước backtick có `<<` (`` x=`echo it's`; y=`cat <<EOF` `` ⏎ `rm -rf src`)
# thì ARITH_X mới thấy lệnh dưới đó (reviewer PR #105).
ARITH_XT = re.compile(r"\\[\s\S]|`(?:[^`\\<]|\\[\s\S]|<(?!<))*`|" + ARITH_X.pattern, re.MULTILINE)
# ARITH_XS (cách đọc strict=4, chỉ bash): như ARITH_X, thêm lệnh thay thế đóng trên cùng dòng (cặp backtick, `$(…)` không lồng
# ngoặc) là một khớp: `<<` trong nó mở heredoc có thân rỗng (bash, zsh đóng nó ở backtick đóng; zsh cả ở `)`), nên
# các dòng sau là lệnh (`` echo `cat <<'EOF'` `` ⏎ `rm -rf src` ⏎ `EOF`: xoá src). Lệnh thay thế kéo qua nhiều dòng thì không
# khớp: heredoc trong nó vẫn mở, thân là dữ liệu.
# Nhánh `$(…)` biết nháy (`)` trong nháy không đóng nó) và không khớp khi có comment (`#` đầu từ: comment có thể chứa `)`);
# `#` giữa từ (`a#b`) là chữ (reviewer PR #109). Backtick kéo qua nhiều dòng không là một khớp: mọi cách nhận nó bằng regex
# đều lệch với backtick đóng mồ côi sau thân heredoc của một backtick nhiều dòng (reviewer PR #109 lần bốn, năm, sáu); muốn bắt
# phải theo dõi trạng thái trong vòng dò heredoc (việc riêng, xem docs 2.8).
ARITH_XS = re.compile(r"\\[\s\S]|`(?:[^`\\\n]|\\[^\n])*`"
                      r"|\$\((?:[^()'\"#\\\n]|(?<=[^\s;&|()<>])#|\\[^\n]|'[^'\n]*'|\"(?:[^\"\\\n]|\\[^\n])*\")*\)|"
                      + ARITH_X.pattern, re.MULTILINE)


def subst_heredoc(cmd):
    """Cổng của strict=4: có `<<` và có backtick hay `$(`. Chỉ chữ, không tách token: mọi cách tách riêng (khác vòng dò heredoc,
    vốn bỏ qua thân heredoc rồi tách lại) đều lệch ở nháy lẻ trong thân heredoc đứng trước hay backtick chữ (reviewer PR #109
    lần hai, ba). Tuyến tính."""
    return "<<" in cmd and ("`" in cmd or "$(" in cmd)
# Here-string `<<<` (keep_shell_heredocs(bash=True)): từ sau toán tử. Đưa vào shell (`bash <<< 'rm -rf src'`, `cat <<< …
# | bash`) thì chuỗi là lệnh, như thân heredoc.
HERESTR_X = re.compile(r"<<<[ \t]*(\$'(?:[^'\\]|\\[\s\S])*'|'[^']*'|\"(?:[^\"\\]|\\[\s\S])*\"|(?:[^\s;&|()<>\\'\"]|\\[\s\S])+)")
# Phép gán hay env (kèm phép gán) trước shell sau ống vẫn là ống vào shell (`| X=1 bash`, `| env bash`, 2.8).
# Giá trị gán không qua `|;&<>()`: `\S*` nuốt cả `| x=<<<a…` nên mỗi here-string quét tới cuối dòng, bậc hai (reviewer).
PIPE_PREFIX = r"(?:[A-Za-z_]\w*=[^\s;&|<>()]*\s+)*(?:env\s+(?:[A-Za-z_]\w*=[^\s;&|<>()]*\s+)*)?"
HS_PIPE_PREFIX = r"(?:[A-Za-z_]\w*=[^ \t\n;&|<>()]*[ \t]+)*(?:env[ \t]+(?:[A-Za-z_]\w*=[^ \t\n;&|<>()]*[ \t]+)*)?"
PIPE_SHELL = re.compile(r"^\s*\|\s*" + PIPE_PREFIX + r"(bash|sh|zsh|dash|pwsh|powershell|cmd)(\.exe)?\b", re.IGNORECASE)
# Tên shell ở đâu đó trong đoạn (đoạn đã cắt ở `|;&` và xuống dòng): here_strings, shell_word. `| shell` ngay sau từ.
SHELL_WORD_ANY = re.compile(r"\b(bash|sh|zsh|dash|pwsh|powershell|cmd)(\.exe)?\b", re.IGNORECASE)
HS_PIPE_SHELL = re.compile(r"[ \t]*\|[ \t]*" + HS_PIPE_PREFIX + r"(bash|sh|zsh|dash|pwsh|powershell|cmd)(\.exe)?\b",
                           re.IGNORECASE)


# shell_word(lead) khớp đúng những chuỗi `\b(bash|sh|zsh|dash|pwsh|powershell|cmd)(\.exe)?\b[^\n|;&]*$` khớp: tên shell trong
# phần sau `\n|;&` cuối cùng (bỏ một `\n` cuối chuỗi: `$` khớp cả trước nó). Regex đó quét `[^\n|;&]*` từ mỗi tên shell:
# bậc hai (`"bash "*10000 + "; cat <<EOF"` 16 giây).
def shell_word(lead):
    tail = lead[:-1] if lead.endswith("\n") else lead
    return SHELL_WORD_ANY.search(tail, max(tail.rfind(c) for c in "\n|;&") + 1)


SPLIT = re.compile(r"\n|;|&&|\|\||\|")
LINE_JOIN = re.compile(r"(?<!\\)((?:\\\\)*)\\\n")  # `\` + xuống dòng mà `\` không bị thoát (`\\`); thay bằng r"\1" là nối dòng
# Dòng dấu mở thân heredoc đưa vào shell (OPEN: <<EOF, shell cha thay biến trong thân; OPEN_RAW: <<'EOF', không thay) và
# dòng dấu đóng (keep_shell_heredocs). Khác \0 của kho chuỗi trong nháy. NOT_LAST theo sau dấu mở khi trên dòng mở, sau
# toán tử heredoc, còn lệnh (`bash <<'EOF' && cd x && bash`): shell nhận thân không phải lệnh cuối dòng. SNAP đánh dấu chỗ
# toán tử heredoc trên dòng mở: env của thân chụp tại đó, trước lệnh sau toán tử (segments, cách đọc parent_env và strict).
OPEN, OPEN_RAW, CLOSE, NOT_LAST, SNAP = "\x02", "\x03", "\x01", "\x04", "\x05"
# segments(strict=True) dời SNAP từ chỗ toán tử tới cuối lệnh chứa toán tử: trước `;`, `&&`, `|`, `&` chạy nền (không phải
# `&>`, `>&`), xuống dòng hay chuỗi `\` không có chữ theo sau. Cùng đoạn nên env chụp vẫn vậy, nhưng SNAP không chen giữa
# shell và cờ (`bash <<EOF +e -c '…'`: SHELL_C, SHELL_C_BODY_STRICT vẫn khớp) hay ngay trước `#`, và `\` trước xuống dòng
# còn nguyên cho LINE_JOIN. Phần trước SNAP là lệnh nhận thân cùng các lệnh chạy nền trước nó: gán tạm của lệnh đó vào env
# của shell con, phép gán sau `&` (`bash <<EOF & D=x`) chạy sau khi shell con đã tách ra thì không.
SNAP_END = re.compile(SNAP + r"((?:[^\n;&|\\]|(?<=[<>])&|&(?=>)|\\+(?=[^\n;&|\\]))*)(?=(\n|$)?)")
# Lệnh nhận thân heredoc là chính shell cục bộ: thân chạy ở thư mục của nó. Không nhận `ssh h bash`, `env -C / bash`...
LOCAL_SHELL = re.compile(r"^(bash|sh|zsh|dash)(\s+-\w+)*\s*$")
# Cờ trước -c không được đúng là tên shell (`-bash`): không thì lần khớp từ mỗi shell trong `bash -bash -bash …` quét lại
# chuỗi cờ tới cuối, bậc hai. Vẫn khớp đúng những chuỗi như khi không chặn: lần khớp đi qua cờ `-<shell>` thì từ cờ
# `-<shell>` cuối cùng cũng khớp (sau `-` là `\b`, sau tên là khoảng trắng, các cờ sau không là shell). Cờ `-\w+` không
# chứa `.exe`; lookahead và chỗ mở cùng IGNORECASE (cả ſ). Chuỗi cờ quét từ các shell khác nhau rời nhau: tuyến tính.
SHELL_C = re.compile(r"\b(bash|sh|zsh|dash|pwsh|powershell)(\.exe)?\s+(-(?!(?:bash|sh|zsh|dash|pwsh|powershell)\s)\w+\s+)*"
                     r"-c(ommand)?\s|\bcmd(\.exe)?\s+(/\w\s+)*/[ck]\s|\beval\s"
                     r"|\|\s*(bash|sh|zsh|dash|pwsh|powershell)(\.exe)?\b",
                     re.IGNORECASE)
# Chuỗi trong nháy, hoặc comment: `#` đầu từ ngoài nháy (sau đầu chuỗi, xuống dòng, hay sau khoảng trắng, `;&|()<>` không
# thoát bằng `\`, của PowerShell là backtick) tới hết dòng. Quét chung một lượt trái→phải để nháy trong comment (`# don't`)
# không mở chuỗi nuốt các dòng sau. Cách che như 6f32d5a (không biết comment, segments(comments=False)) vẫn ở trong phép hợp:
# nó cho cả nhãn chỉ có nhờ nháy ghép sai (`true | cd /tmp/x && rm -rf y #'⏎cat <<'EOF' \⏎# don't $x⏎EOF`: bash xoá ./y).
QUOTED = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'[^']*'|(?<![^ \t\n;&|()<>])(?<!\\[ \t;&|()<>])#[^\n]*")
QUOTED_PS = re.compile(r"\"[^\"]*\"|'[^']*'|(?<![^ \t\n;&|()<>])(?<!`[ \t;&|()<>])#[^\n]*")  # không escape bằng \ ("C:\x\" trọn)
QUOTED_6F32D5A = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'[^']*'")
QUOTED_PS_6F32D5A = re.compile(r"\"[^\"]*\"|'[^']*'")
# segments(exact=True) che nháy như 6f32d5a và che cả comment như một chuỗi (cất vào kho như chuỗi trong nháy): `#` mở một
# từ (sau khoảng trắng, `;&|()` hay đầu dòng, ngoài nháy) tới hết dòng. Nháy lẻ trong comment (`# don't`) không còn ghép
# với nháy của lệnh sau thành một chuỗi nuốt lệnh.
COMMENT = r"|(?:(?<=[\s;&|()])|^)#[^\n]*"
QUOTED_X = re.compile(QUOTED_6F32D5A.pattern + COMMENT, re.MULTILINE)
QUOTED_PS_X = re.compile(QUOTED_PS_6F32D5A.pattern + COMMENT, re.MULTILINE)
# segments(strict=True) của bash: `\` ngoài nháy thoát ký tự sau (`echo it\'s`), khớp trước để nháy đó không mở một chuỗi
# ghép với nháy của lệnh sau. `\` + xuống dòng không khớp (`.` không qua `\n`): cách đọc không nối dòng vẫn tách ở đó.
# Nháy ANSI-C `$'…'` khớp trước cả hai: `\'` bên trong là nháy thoát, không đóng chuỗi (`echo $'it\'s'; rm -rf src 'x'`).
# Ký tự thoát ngoài nháy ăn luôn các `#` dính sau nó: `#` sau một ký tự đã thoát nằm giữa từ, không mở comment (`echo a\|#b`,
# `a\ #b`, `a\\\|#b`: oracle 2.8 và reviewer PR #102 tìm ra cách đọc pure bỏ cả dòng sau đó). Quét trái sang phải nên chẵn
# lẻ của `\` tự đúng: `a\\|#b` là `\\` rồi dấu tách thật, `#` mở comment.
QUOTED_XB = re.compile(r"\$'(?:[^'\\]|\\.)*'|\\.#*|" + QUOTED_X.pattern, re.MULTILINE)
# QUOTED_XBT (cách đọc strict=2): như QUOTED_XB, thêm cặp backtick khớp trọn (nhánh ký tự thoát đứng trước nên backtick đã
# thoát không mở cặp); keep giữ hai dấu backtick và che nháy phần trong như bên ngoài. Nháy trong backtick không ghép với nháy
# bên ngoài, vì bash đọc backtick là một khối (`` echo `echo a'` `` ⏎ `rm -rf src` ⏎ `echo 'x'` xoá src: verifier PR #102);
# lệnh trong nó vẫn được đọc, chuỗi trong nháy bên trong thì không (`` n=`grep -c 'rm -rf src' f` ``: reviewer PR #103 lần
# hai). Là cách đọc thêm, không sửa QUOTED_XB tại chỗ: bước dò heredoc (ARITH_X) không biết backtick, nên đổi QUOTED_XB làm
# mất nhãn ở backtick có nháy lẻ rồi heredoc có thay lệnh trong thân (reviewer PR #103).
QUOTED_XBT = re.compile(r"\$'(?:[^'\\]|\\.)*'|\\.#*|`(?:[^`\\]|\\.)*`|" + QUOTED_X.pattern, re.MULTILINE)
# quoted_sub(rx, f, text) là rx.sub(f, text) với rx là QUOTED, QUOTED_6F32D5A hay QUOTED_X. Nháy kép chưa đóng: nhánh
# `"(?:[^"\\]|\\.)*"` quét hết DQ_RUN rồi hỏng, và rx.sub thử lại từ mỗi `"` trong phần đó: bậc hai (`'\\"'*20000` 6,7
# giây). Mọi `"` trong phần đó là `\"` của lần quét đầu, nên lần quét từ chúng cùng nhịp với nó từ ký tự sau và cũng hỏng:
# bỏ qua. Khớp của rx chỉ mở bằng `"`, `'` hay `#`.
DQ_RUN = re.compile(r"\"(?:[^\"\\]|\\.)*")


def quoted_sub(rx, f, text):
    out, pos, dead = [], 0, 0
    for c in re.finditer("[\"'#]", text):
        at = c.start()
        if at < pos or text[at] == '"' and at < dead:
            continue
        m = rx.match(text, at)
        if m:
            out += [text[pos:at], f(m)]
            pos = m.end()
        elif text[at] == '"':
            dead = DQ_RUN.match(text, at).end()
    return "".join(out) + text[pos:]


# Thân -c cho segments(exact=True) gỡ ra: shell, các cờ, một cụm cờ có chữ c (-c, -lc, -ec), `--` nếu có, rồi chuỗi nháy
# đơn hay kép. Shell mở ở mọi chỗ `\b` của 96f49a6 nhận, cả sau `-` (`git-bash`, `-bash`). Cờ trước cụm c: `-x`,
# `--tên`, cụm kết thúc bằng o kèm tên (`-o pipefail`, `+O extglob`, `-euo pipefail`). Tên mở bằng `\w`, không bằng `-`:
# `-o -o …` chỉ tách được một cách, không backtrack mũ. Không `-` nào trong cờ đứng ngay trước shell + khoảng trắng, tên
# không là shell: lần khớp từ một shell không đi qua chỗ một shell khác mở (`bash -o bash -o …`, `--bash --bash …`,
# `--x-bash …` quét lại tới cuối từ mỗi shell: bậc hai), thân vẫn được gỡ từ shell sau. Cụm c tìm chữ c bằng lookahead
# rồi lấy trọn cụm: `[A-Za-z]*c[A-Za-z]*` backtrack bậc hai trên cụm dài nhiều chữ c.
_SHELL_C_HEAD = (r"(?<!\w)((?:bash|sh|zsh|dash)(?:\.exe)?)"
                 r"(?:\s+(?:--?(?!(?:bash|sh|zsh|dash)\s)\w(?:\w|-(?!(?:bash|sh|zsh|dash)\s))*"
                 r"|[-+][A-Za-z]*o\s+(?!(?:bash|sh|zsh|dash)\b)\w+))*?"
                 r"\s+-(?=[A-Za-z]*c)[A-Za-z]+(?:\s+--)?\s+")
SHELL_C_BODY = re.compile(_SHELL_C_HEAD + r"('[^']*'|\"(?:[^\"\\]|\\.)*\")", re.IGNORECASE)
# Thân -c viết theo nháy của PowerShell (reviewer PR #110 lần sáu): nháy đơn có `''` là một `'` chữ, nháy kép thoát bằng
# backtick hay `""`, here-string `@'`/`@"` mở cuối dòng (phần đóng `'@`/`"@` đầu dòng tìm riêng trong shell_c_bodies: lazy
# tới cuối lệnh ở mỗi chỗ mở là bậc hai).
PS_SHELL_C_BODY = re.compile(_SHELL_C_HEAD + r"(@['\"][ \t]*\r?\n|'(?:[^']|'')*'|\"(?:[^\"`]|`[\s\S]|\"\")*\")",
                             re.IGNORECASE)
PS_BACKTICK = re.compile(r"`([\s\S])|\"\"")
PS_BACKTICK_CHARS = {"n": "\n", "t": "\t", "r": "\r", "0": "\0", "a": "\a", "b": "\b", "f": "\f", "v": "\v", "e": "\x1b"}
NO_QUOTES = str.maketrans("", "", "'\"`")
# Đầu một câu lệnh trong thân đã bỏ nháy (thân nối bằng NUL, mở bằng NUL): sau NUL, xuống dòng, `;`, `&`, `|`, `(`, `{`, `!`
# hay từ khoá mở lệnh, kèm mọi khoảng trắng theo sau (reviewer PR #110 lần bảy, lần tám: không giới hạn độ dài khoảng trắng).
# Vị trí đầu câu lệnh là chỗ kết thúc của mỗi lần khớp.
STMT_START = re.compile(r"(?:[\0\n;&|({!]|(?<![\w-])(?:then|do|else|elif|if|while|until|time)[ \t])[ \t]*")


class ShBodies:
    """Thân shell lồng của một lệnh PowerShell, để biết một đoạn có nằm trong thân không (contains), tính một lần mỗi lệnh.
    - raw: các thân gỡ theo bash (shell_c_bodies, đúng tập của 7f74e11) nối bằng NUL; đoạn là chuỗi con nguyên văn thì nằm
      trong thân, như 7f74e11.
    - flat: mọi thân, cả thân gỡ theo nháy PowerShell (`''`, here-string, reviewer lần sáu), bỏ nháy và backtick, nối bằng
      NUL. Bỏ ký tự ở cả hai phía giữ quan hệ chuỗi con: đoạn mà các cách đọc PowerShell tách ra còn dính nháy thừa vẫn
      khớp. Chỉ khớp ở đầu một câu lệnh (starts, STMT_START): Remove-Item ngoài thân trùng chữ mà thân echo, grep hay
      here-string nhắc tới không khớp (lần bảy, tám). Thân gỡ theo PowerShell không so nguyên văn ở mọi chỗ: lần tám.
    - Tuyến tính: starts tính một lần; kết quả nhớ theo chuỗi đã bỏ nháy (nhiều đoạn cùng chuỗi chỉ tìm một lần); tổng số
      ký tự mà các chỗ trùng xét qua mọi đoạn phải so (mỗi chỗ trùng so đủ độ dài chuỗi: chỗ trùng chồng nhau của chuỗi có
      chu kỳ, reviewer lần chín) không quá hai lần độ dài flat cộng 4096, quá thì coi là trong thân (đọc thêm theo bash:
      chỉ thêm nhãn).
    - Thân here-string đọc với dòng đóng chỉ ở cột đầu (col0) mà bản cho phép khoảng trắng không có nằm ở phần riêng (flat,
      starts, ngân sách riêng): phần của bản trước giữ y nguyên ngân sách, contains là hoặc của hai phần nên chỉ thêm nhãn
      (reviewer PR #113: thân col0 nối chung làm ngân sách lớn ra, đoạn có chu kỳ thôi được coi là trong thân, mất nhãn)."""
    def __init__(self, cmd):
        self.cmd, self.any = cmd, None

    def load(self):  # lười: lệnh không có đoạn xoá đệ quy nào thì không gỡ thân
        cmd = self.cmd
        self.raw = "\0".join(shell_c_bodies(cmd))
        bodies = shell_c_bodies(cmd, ps=True, col0s=(False,))
        seen = set(bodies)
        extra = [b for b in shell_c_bodies(cmd, ps=True) if b not in seen]
        self.any = bool(bodies or extra)
        self.parts = [ShFlat(b) for b in (bodies, extra) if b]
        self.memo = {}

    def contains(self, full):
        if self.any is None:
            self.load()
        f = full.strip()
        if not self.any or not f:
            return False
        if f in self.raw:
            return True
        n = f.translate(NO_QUOTES)
        if not n:
            return False
        if n not in self.memo:
            self.memo[n] = any(p.find(n) for p in self.parts)
        return self.memo[n]


class ShFlat:
    """Một phần của ShBodies: các thân bỏ nháy và backtick nối bằng NUL, chỗ mở câu lệnh, ngân sách so chuỗi riêng."""
    def __init__(self, bodies):
        self.flat = "\0" + "\0".join(bodies).translate(NO_QUOTES)
        self.starts = {m.end() for m in STMT_START.finditer(self.flat)}
        self.budget = 2 * len(self.flat) + 4096

    def find(self, n):
        i = self.flat.find(n)
        while i >= 0:
            if i in self.starts:
                return True
            self.budget -= len(n)
            if self.budget < 0:
                return True
            i = self.flat.find(n, i + 1)
        return False
# Thân -c cho segments(strict=True) gỡ ra: shell, các cờ, một cụm cờ có chữ c (-c, -lc, +c, -co pipefail), các cờ, `--` hay
# `-` lẻ nếu có, rồi chuỗi nháy đơn, kép hay ANSI-C `$'…'`. Shell mở ở mọi chỗ `\b` của 96f49a6 nhận, cả sau `-`
# (`git-bash`, `-bash`). Cờ: `-x`, `+e`,
# `--tên`, cụm kết thúc bằng o kèm tên (`-o pipefail`, `+O extglob`, `-euo pipefail`, `-o 'pipefail'`), `--rcfile`/
# `--init-file` kèm tham số. Cụm c là token giống cụm c đầu tiên như bash đọc (có o thì thử kèm tên trước); cờ trước nó
# không được giống cụm c, không thì `bash -c -c …` (không thân) thử cụm c ở từng `-c` rồi quét tới cuối, bậc hai. Cờ kèm tên
# thử trước cờ trơn: ngược lại `'pipefail'` của `-c -o 'pipefail' '…'` thành thân. Tên mở bằng `\w` hay nháy, tham số không
# mở bằng `-`/`+`: `-o -o …`, `--rcfile --rcfile …` chỉ tách được một cách, không backtrack mũ. Không cờ, tên hay tham số nào
# đi qua chỗ một shell khác mở (không `-` hay ký tự không phải chữ nào đứng ngay trước shell + khoảng trắng, tên không là
# shell, trong nháy không có khoảng trắng): lần khớp từ một shell không quét lại tới cuối qua các shell sau (`bash -o bash
# -o …`, `--x-bash …`, `--rcfile /bash …`: bậc hai), thân vẫn được gỡ từ shell sau. Cụm c tìm chữ c bằng lookahead rồi lấy
# trọn cụm: `[A-Za-z]*c[A-Za-z]*` backtrack bậc hai trên cụm dài nhiều chữ c. Cách đọc exact giữ SHELL_C_BODY (regex của
# 1667825): sửa nó tại chỗ từng làm lệnh lồng (`bash … -c "… sh -c '…'"`) mất nhãn.
_SH = r"(?:bash|sh|zsh|dash)"
_NOT_SH = rf"(?!{_SH}(?:\.exe)?\s)"
_WORD = rf"\w(?:\w|-(?!{_SH}\s))*"
_QUOTED = r"(?:'[^'\s]*'|\"[^\"\s]*\")"
_NAME = rf"(?:(?!{_SH}\b){_WORD}|{_QUOTED})"
_ARG = rf"(?:(?![-+]){_NOT_SH}(?:\w|[^\s\w'\"]{_NOT_SH})+|{_QUOTED})"
_FLAG = rf"(?:[-+][A-Za-z]*o\s+{_NAME}|--(?:rcfile|init-file)\s+{_ARG}|(?:--?|\+)(?!{_SH}\s){_WORD})"
_C = r"[-+](?=[A-Za-z]*c)"
_STRICT_HEAD = (rf"(?<!\w)({_SH}(?:\.exe)?)(?:\s+(?!{_C}[A-Za-z]+\s){_FLAG})*?"
                rf"\s+{_C}(?:(?=[A-Za-z]*o)[A-Za-z]+\s+{_NAME}|[A-Za-z]+)(?:\s+{_FLAG})*?"
                rf"(?:\s+--?)?\s+")
SHELL_C_BODY_STRICT = re.compile(_STRICT_HEAD + r"('[^']*'|\"(?:[^\"\\]|\\.)*\"|\$'(?:[^'\\]|\\.)*')", re.IGNORECASE)
# Thân -c theo nháy PowerShell sau cờ mà phần đầu của SHELL_C_BODY không nhận (`+e -c`): ps_shell_c_bodies đọc thêm bằng
# phần đầu strict, chỉ thêm thân (reviewer PR #110 lần mười).
PS_SHELL_C_BODY_STRICT = re.compile(_STRICT_HEAD + PS_SHELL_C_BODY.pattern[len(_SHELL_C_HEAD):], re.IGNORECASE)
ASSIGN = re.compile(r"(?:^|\s)([A-Za-z_][A-Za-z0-9_]*)=(\"[^\"]*\"|'[^']*'|\S+)")
ASSIGN_EMPTY = re.compile(r"(?:^|\s)([A-Za-z_][A-Za-z0-9_]*)=(\"[^\"]*\"|'[^']*'|\S*)")  # pure: `D=` gán rỗng (73226cf)
# Đoạn (đã che nháy, bỏ comment) đổi biến của shell: toàn từ NAME=VALUE, hay lệnh export/declare/typeset/local/readonly.
ASSIGN_STMT = re.compile(r"^(?:export|declare|typeset|local|readonly)(?:\s|$)|^(?:[A-Za-z_][A-Za-z0-9_]*=\S*(?:\s+|$))+$")
# segments(strict=True): lệnh gán biến mà ASSIGN không thấy. read, mapfile, readarray, getopts, local, for, printf -v, wait -p
# gán các tên trong đoạn, kể cả tên dính redirection, trong nháy hay dính cờ (`read D<f`, `printf -v "D" /`, `printf -vD /`):
# không biết giá trị. unset (trừ -f) làm biến rỗng. eval, source, `.` đầu lệnh (cả sau gán tạm `x=1 . ./e.sh`) chạy mã bất
# kỳ: không biết biến nào.
SETS_NAMES = {"read", "mapfile", "readarray", "getopts", "local", "for"}
EVAL = re.compile(r"(?<![\w-])(?:eval|source)(?![\w-])"
                  r"|^(?:[({!]\s*|(?:[A-Za-z_]\w*=\S*|if|then|do|else|elif|while|until|builtin|command|time)\s+)*"
                  r"\.(?=\s|$)")
IDENT = re.compile(r"[A-Za-z_]\w*")
# segments(pure=True): đoạn (đã che nháy, bỏ comment cuối) là phép gán thuần: toàn từ NAME=VALUE, hay export/declare/
# typeset/readonly không cờ, chỉ kèm NAME hay NAME=VALUE (`export D` giữ giá trị). `local` ngoài hàm lỗi, trong hàm chỉ
# gán trong hàm: không thuần.
PURE_STMT = re.compile(r"^(?:(?:export|declare|typeset|readonly)(?:\s+[A-Za-z_][A-Za-z0-9_]*(?:=\S*)?)*"
                       r"|(?:[A-Za-z_][A-Za-z0-9_]*=\S*(?:\s+|$))+)\s*$")
# Lệnh ghép (if, while, until, for, select, case, nhóm và thân hàm `{ }`): thân có thể không chạy hay chạy nhiều lần. Từ mở
# đứng riêng được đếm ở mọi chỗ trong đoạn (bash nhận cả `true &if`, `$(if`, `if(`, `f(){`; đếm thừa chỉ làm thêm biến thành
# không biết), từ đóng chỉ ở đầu đoạn (port blissful-dirac 5b32600).
COMPOUND_OPEN = re.compile(r"(?<![^\s&()`'\"])(?:if|while|until|for|select|case|\{)(?![^\s&|;()<>])")
COMPOUND_CLOSE = re.compile(r"(?:fi|done|esac|\})(?![^\s&|;()<>`])")
# Tên hàm không chứa `{`, `}`: chuỗi ngoặc dài không làm regex quay lui bậc hai.
FUNC_DEF = re.compile(r"(?:^|[\s;&|(){}])(?:function\s+([^\s(){}<>&|;'\"=$`]+)|([^\s(){}<>&|;'\"=$`]+)\s*\(\s*\))")
# Lệnh nhận tên biến dính cờ (`read -aD`, `printf -vD`, `wait -pD`, `declare -nD`...).
NAME_FLAGS = {"read", "mapfile", "readarray", "printf", "wait", "declare", "typeset", "local", "export", "readonly"}
CD = re.compile(r"^(cd|pushd|set-location|sl|push-location)\s+(.+)$", re.IGNORECASE)
# cd có đúng MỘT đích (bản đã che nháy): không cờ, không nhiều tham số, không `&` (chạy nền ở shell con).
CD_WORD = re.compile(r"^(cd|pushd|set-location|sl|push-location)\s+[^\s&-][^\s&]*\s*$", re.IGNORECASE)
CHDIR_NAMES = r"cd|pushd|popd|chdir|set-location|sl|push-location|pop-location|source"  # chdir: builtin của zsh
# Lệnh đổi thư mục ở vị trí lệnh bất kỳ trong đoạn (`builtin cd`, `time cd`, `FOO=1 cd`, `source`), hoặc `.` đầu lệnh.
CHDIR = re.compile(r"(?:^|[\s({!`;&|\\\"'])(?:" + CHDIR_NAMES + r")"
                   r"(?=[\s;&|(){}<>`\"']|$)"
                   r"|^(?:[({!`]\s*|(?:[A-Za-z_]\w*=\S*|builtin|command|time|-p|if|then|do|else|elif|while|until)\s+)*\.(?=\s|$)",
                   re.IGNORECASE)
# `&` chạy nền còn lệnh theo sau trong cùng đoạn (dò trên bản đã che nháy). Không phải `>&`, `<&`, `&>`; `&&` đã tách,
# `&` đầu đoạn là của `|&`.
BACKGROUND = re.compile(r"[^<>|&]&(?![>&])\s*\S")
# Một từ shell: chữ không trắng ghép với chuỗi nháy (`/tmp/w/"x y"` là một đích, reviewer PR #110). `\'`, `\"` ngoài nháy và
# `\x` trong nháy kép là chữ, không mở hay đóng nháy (reviewer PR #110 lần hai). Nhóm chỉ dừng ở nháy không đóng: phần không
# trắng còn lại thuộc từ như `\S+` cũ (`/tmp/w/it's`); `\ ` tách như cũ. Nháy mở đầu từ mà không đóng (`"a /tmp/\"`: bash báo
# lỗi cú pháp, không chạy) thì đọc như TOKEN cũ.
TOKEN = re.compile(r"(?:\"(?:\\[\s\S]|[^\"\\])*\"|'[^']*'|\\\S|[^\s\"'])+(?:[\"']\S*)?|\"[^\"]*\"|'[^']*'|\S+")
# PowerShell thoát bằng backtick, `\` là chữ (`"build\" , "src"` là hai chuỗi, reviewer PR #110 lần ba): giữ cách tách của main.
PS_TOKEN = re.compile(r"\"[^\"]*\"|'[^']*'|\S+")
# Nháy đơn có `''` (một nháy chữ): `'build''dist'` là build'dist (nhóm 1). Chuỗi nháy kép khớp trước, không lấy: trong nháy
# kép `'` là chữ (reviewer PR #129). Chuỗi nháy đơn thường cũng khớp (không lấy) để `"` bên trong nó không mở nháy kép.
PS_SQ_WORD = re.compile(r"\"[^\"]*\"|('[^']*'(?:'[^']*')+)|'[^']*'")
PS_COMMA_ITEM = re.compile(r"(?:'[^']*'|\"[^\"]*\"|[^,'\"])+")  # phần tử của mảng `a,'b',c` (phẩy trong nháy là chữ)
PS_HS_OPEN = re.compile(r"@(['\"])[ \t]*\r?\n")
# Chỉ chặn chữ trước tên (như `\b` của HS_PIPE_SHELL): `bash-static`, `zsh-5.9` vẫn là shell (reviewer PR #127 vòng ba).
PS_SH_WORD = re.compile(r"\b(?:bash|sh|zsh|dash|ksh|wsl)", re.IGNORECASE)


def ps_sh_herestrings(cmd):
    """Thân các here-string PowerShell (`@'…'@`, `@"…"@`) có thể tới bash, sh, wsl…: văn bản bash (reviewer PR #127).
    Ống có nhiều dạng (`|` rồi xuống dòng, backtick nối dòng, `| Out-String | bash`, `(@'…'@) | bash`, biến), nên nhận
    rộng: mọi here-string đóng trước một tên shell ở đâu đó sau nó. Nhận rộng chỉ đưa đoạn về cách đọc của main.
    Here-string đóng ở `'@` (`"@`) đầu dòng đầu tiên. Tuyến tính: mỗi lần tìm dấu đóng đi tiếp sau nó; dấu nháy không tìm
    thấy dấu đóng thì các lần mở sau cùng nháy cũng không có."""
    last = -1
    for w in PS_SH_WORD.finditer(cmd):
        last = w.start()
    out, pos, dead = [], 0, set()
    for m in PS_HS_OPEN.finditer(cmd):
        q = m.group(1)
        if m.start() < pos or q in dead:
            continue
        j = cmd.find("\n" + q + "@", m.end() - 1)
        if j < 0:
            dead.add(q)
            continue
        pos = j + 3
        if last >= pos:
            out.append(cmd[m.end():j])
    return out


# Token `--%` kết thúc ở khoảng trắng hay ký tự ForceStartNewToken (`--%;` vẫn là stop-parsing; reviewer PR #127 vòng năm),
# và đứng ngay sau `;`, `|`, `&`, `(`: đầu câu lệnh thì là lỗi cú pháp (cả lệnh không chạy), sau `&` toán tử gọi là stop-parsing; cả
# hai đều không chạy phần sau (reviewer PR #127 vòng sáu, bảy).
PS_PCT = re.compile(r"(?<![^\s;|&(])--%(?=[\s&(),;{|}]|$)")
PS_PCT_TOK = re.compile(r"--%(?=[&(),;{|}]|$)")  # token PS_TOKEN mở bằng `--%` là stop-parsing (`--%,ri`)
# Phần nguyên văn (tokenizer GetVerbatimCommandArgument): tới `\r`, `\n`, hay `|`, `&&` ngoài nháy kép; nháy kép chưa đóng
# kéo tới hết dòng. Nháy kép gồm cả nháy cong “ ” „ (IsDoubleQuote). Các nhánh mở bằng ký tự khác nhau nên không quay lui.
PS_PCT_BODY = re.compile("(?:[\"\u201c\u201d\u201e][^\"\u201c\u201d\u201e\r\n]*[\"\u201c\u201d\u201e]?|&(?!&)"
                         "|[^\"\u201c\u201d\u201e\r\n|&])*")


def ps_pct_regions(cmd):
    """Phần sau mỗi `--%` (stop-parsing) tới hết dòng, hay `|`, `&&` ngoài nháy kép: PowerShell chuyển nguyên văn cho lệnh
    native, kể cả qua `;`, nên đoạn trong đó không phải lệnh PowerShell (reviewer PR #127 vòng bốn, năm). `--%` trong
    phần đã gom là chữ. Tuyến tính: các phần không chồng nhau, mỗi phần quét một lần."""
    out, pos = [], 0
    for m in PS_PCT.finditer(cmd):
        if m.start() < pos:
            continue
        b = PS_PCT_BODY.match(cmd, m.end())
        out.append(b.group())
        pos = b.end()
    return out


# Shell khác bash/sh/zsh/dash (2.8): `ksh -c 'rm -rf src'` xoá src nhưng các regex gỡ thân chỉ biết bốn tên. other_sh viết lại
# tên thành bash để đọc thêm; chỉ cộng nhãn (bản gốc vẫn đọc như trước). Chỉ ở vị trí lệnh: đầu lệnh hay sau `;`, `|`, `&`,
# `(`, `{`, xuống dòng, qua tối đa 8 phép gán, 4 lệnh tiền tố (env, sudo…) và từ khoá (then, do…), cả theo đường. Chữ trùng
# tên ở chỗ khác (tiêu đề, đối số, tên file: `--title "Add fish support"`, `grep -c fish`, `cat > ash`) không phải shell:
# viết lại thì heredoc, here-string, chuỗi bị đọc thành thân (reviewer PR #130). Giá trị phép gán và cờ không chứa ký tự mở
# vị trí lệnh (`;|&({`): các lần thử khớp không chồng nhau nên tuyến tính (reviewer PR #130 vòng hai: `x=(`×n bậc hai).
OTHER_SH = re.compile(r"(?:^|(?<=[;|&\n({]))([ \t]*(?:(?:then|do|else|elif|if|while|until|!)[ \t]+){0,2}"
                      r"(?:\w+=[^\s;|&({]*[ \t]+){0,8}"
                      r"(?:(?:env|sudo|doas|exec|command|nohup|time|busybox)[ \t]+(?:-[^\s;|&({]*[ \t]+){0,4}){0,4}"
                      r"(?:[\w.~/-]*/)?)(?:ksh|mksh|pdksh|oksh|loksh|yash|posh|ash|fish|tcsh|csh)(?:\.exe)?(?=[ \t])",
                      re.IGNORECASE)


# Launcher distro WSL (2.8): `ubuntu run '…'`, `ubuntu2204.exe run …`, `debian -c …` chạy dòng lệnh sau bằng shell Linux; viết lại
# thành `bash -c` để các bước gỡ thân đọc. Chỉ ở vị trí lệnh (đầu lệnh hay sau `;|&\n({`, qua `&` gọi lệnh và đường), như
# OTHER_SH: chữ `ubuntu run` trong chuỗi hay đối số không phải lệnh. Đường không chứa ký tự mở vị trí lệnh nên tuyến tính.
DISTRO_RUN = re.compile(r"(?:^|(?<=[;|&\n({]))([ \t]*)(?:(?<![&|>])&[ \t]*)?(?:[\w.~/\\:-]*[\\/])?"
                        r"(?:ubuntu[\d.]*|debian|kali(?:-linux)?|alpine|fedoraremix|archlinux|oraclelinux\w*|opensuse[\w.-]*"
                        r"|sles[\w.-]*)(?:\.exe)?[ \t]+(?:run|-c)(?=[ \t])", re.IGNORECASE)


def other_sh(cmd):
    out = OTHER_SH.sub(r"\1bash", cmd)
    return out if out != cmd else None


# Shell khác đọc lệnh từ stdin (2.8): tên dính heredoc hay here-string (`ksh<<'EOF'`, `ksh<<<'…'`) hay đứng cuối lệnh, thường sau
# ống (`echo 'rm -rf src' | ksh`). OTHER_SH đòi khoảng trắng sau tên; OTHER_SH_STDIN nhận thêm `<` hay cuối lệnh (khoảng trắng rồi
# hết chuỗi, xuống dòng, `;`, `|`, `&`, `)`), cùng tiền tố và vị trí lệnh. Đọc cạnh other_sh của main: chỉ cộng nhãn.
OTHER_SH_STDIN = re.compile(OTHER_SH.pattern.replace(r"(?:\.exe)?(?=[ \t])", r"(?:\.exe)?(?=<|[ \t]*(?:$|[\n;|&)]))"),
                            re.IGNORECASE)
assert OTHER_SH_STDIN.pattern != OTHER_SH.pattern


def other_sh_stdin(cmd):
    out = OTHER_SH_STDIN.sub(r"\1bash", cmd)
    return out if out != cmd else None


# Tên shell khác ngoài danh sách của OTHER_SH (2.8): ksh93, rksh(93), lksh, osh, ysh, xonsh, elvish, nu chạy thân `-c` (`rm -rf
# src` hợp lệ ở mọi shell này), cùng `fish --command …`/`--command=…` (dạng dài của -c). Cùng tiền tố và vị trí lệnh như OTHER_SH;
# other_sh_more viết lại thành bash (và `--command` thành `-c`), đọc cạnh other_sh của main: chỉ cộng nhãn.
_OTHER_SH_NAMES = r"(?:ksh|mksh|pdksh|oksh|loksh|yash|posh|ash|fish|tcsh|csh)"
assert _OTHER_SH_NAMES in OTHER_SH.pattern
OTHER_SH_MORE = re.compile(OTHER_SH.pattern.replace(_OTHER_SH_NAMES, r"(?:ksh93|rksh93|rksh|lksh|osh|ysh|xonsh|elvish|nu)"),
                           re.IGNORECASE)
FISH_LONG_C = re.compile(OTHER_SH.pattern.replace(_OTHER_SH_NAMES + r"(?:\.exe)?(?=[ \t])", r"fish(?:\.exe)?[ \t]+--command(?:=|[ \t]+)"),
                         re.IGNORECASE)
assert FISH_LONG_C.pattern != OTHER_SH.pattern


def other_sh_more(cmd):
    out = FISH_LONG_C.sub(r"\1bash -c ", OTHER_SH_MORE.sub(r"\1bash", cmd))
    return out if out != cmd else None


# Tên shell thêm đọc lệnh từ stdin (2.8): ksh93, rksh(93), lksh, osh, ysh, xonsh chạy thân từ stdin khi stdin không phải terminal,
# như ksh. Tên dính heredoc hay here-string (`ksh93<<'EOF'`, `lksh<<<'…'`) hay đứng cuối lệnh (`; xonsh`): OTHER_SH_STDIN với các
# tên này, viết lại thành bash. Không có nu, elvish (chưa rõ chúng chạy stdin không cờ). Ống vào các tên này qua đường hay tiền tố
# do pipe_sh_path đọc. Đọc cạnh bản gốc: chỉ cộng nhãn.
_MORE_STDIN_NAMES = r"(?:ksh93|rksh93|rksh|lksh|osh|ysh|xonsh)"
OTHER_SH_MORE_STDIN = re.compile(OTHER_SH_STDIN.pattern.replace(_OTHER_SH_NAMES, _MORE_STDIN_NAMES), re.IGNORECASE)
assert OTHER_SH_MORE_STDIN.pattern != OTHER_SH_STDIN.pattern


def other_sh_more_stdin(cmd):
    out = OTHER_SH_MORE_STDIN.sub(r"\1bash", cmd)
    return out if out != cmd else None


# OTHER_SH với đường kiểu Windows (`C:\tools\ksh.exe -c …`, ở PowerShell) và `\ksh` (bash bỏ qua alias, vẫn chạy ksh): đường
# nhận cả `\` và `:` như DISTRO_RUN. Đọc cạnh other_sh của main, không thay (2.8).
OTHER_SH_WIN = re.compile(OTHER_SH.pattern.replace(r"(?:[\w.~/-]*/)?)", r"(?:[\w.~/\\:-]*[\\/])?)"), re.IGNORECASE)
assert OTHER_SH_WIN.pattern != OTHER_SH.pattern


def other_sh_win(cmd):
    out = OTHER_SH_WIN.sub(r"\1bash", cmd)
    return out if out != cmd else None


# Tên lệnh có nháy ở vị trí lệnh (`'rm' -rf src`, `"rm" -rf src`, `r'm' -rf src`, `'/bin/bash' -c …`, 2.8): shell bỏ nháy rồi
# chạy đúng lệnh đó, mà các luật của SUSPICIOUS khớp tên trần. Vị trí lệnh và phần tiền tố như OTHER_SH; từ lệnh chỉ gồm chữ,
# số, `._/~-` và các đoạn nháy đơn hay kép của chúng (không `$`, không khoảng trắng trong nháy), có ít nhất một nháy.
# Nhóm 2 không mơ hồ (mỗi ký tự đầu chỉ mở được một nhánh): `(tok)*(quoted)(tok)*` thử mọi cách chọn đoạn nháy "bắt buộc" khi
# lookahead hỏng, bậc hai trên dãy `'a'` dài (reviewer PR #133). Từ không có nháy thì lambda trả nguyên.
QUOTED_CMD = re.compile(OTHER_SH.pattern[:OTHER_SH.pattern.index(r"(?:[\w.~/-]*/)?)")] + r")"
                        r"((?:[\w.~/-]|'[\w.~/-]*'|\"[\w.~/-]*\")+)"
                        r"(?=[ \t;|&)\n]|$)", re.IGNORECASE)
# Delimiter heredoc theo cả từ của bash (`<<E'OF'`, `<<E\OF` là EOF), cùng cách đọc chỉ đoạn đầu (`<<'EOF'x` thành EOF) mà bộ dò
# heredoc của audit dùng: dòng khớp một trong hai cách đọc đều giữ nháy (reviewer PR #133).
HEREDOC_DELIM = re.compile(r"<<-?[ \t]*((?:\\?[\w.~/-]|'[\w.~/-]*'|\"[\w.~/-]*\")+)")
HEREDOC_DELIM_HEAD = re.compile(r"<<-?[ \t]*(?:'([\w.~/-]+)'|\"([\w.~/-]+)\"|\\?([\w.~/-]+))")


# Tiền tố có giá trị (2.8): sau sudo/doas/env/exec nhận thêm một giá trị sau cờ thật sự nhận giá trị (sudo `-u x`, `-g`, `-C`,
# `-D`, `-p`, `-r`, `-t`, `-T`, `-R`, `-c` và cờ dài tương ứng; doas `-u`; env `-u`, `-C`; exec `-a`). Không nhận env `-S` (chuỗi
# sau nó là chính lệnh), sudo `-U`, doas `-C` (chỉ liệt kê hay kiểm cấu hình, không chạy lệnh) (reviewer PR #136 lần ba). Cờ gộp chỉ
# khi các chữ đứng trước đều là cờ không nhận giá trị (`-Eu x`), và phép gán sau sudo/env (`env FOO=1`, `env -i PATH=/bin`).
# Phần cờ có giá trị phân biệt hoa thường (`(?-i:…)`: `-H`, `-P` của sudo không nhận giá trị) và phải hết từ ngay sau chữ cờ
# (`-uroot` là giá trị dính liền, từ sau là lệnh). Cờ không nhận giá trị không ăn từ sau: nhận bừa thì tên lệnh thật thành
# "giá trị" và đối số trùng tên shell bị đọc là shell (`time -p wc -l ash <<< …`, `sudo -H grep ksh <<< …`; reviewer PR #136).
# Bản của main (OTHER_SH,
# QUOTED_CMD) đọc cạnh bản mở rộng, không bị thay: chỉ cộng nhãn.
_PREFIX_MAIN = r"(?:(?:env|sudo|doas|exec|command|nohup|time|busybox)[ \t]+(?:-[^\s;|&({]*[ \t]+){0,4}){0,4}"
# `{}` (xargs -I{}, -I {}, -i{}) không mở vị trí lệnh (chỉ `{` rồi khoảng trắng mới mở): cờ và giá trị nhận nó, ký tự đầu `{` chỉ
# vào nhánh `\{\}` nên vẫn tuyến tính (2.8).
_PFX_OPT = r"-[^\s;|&({]*(?:\{\}[^\s;|&({]*)*"
# Giá trị sau cờ có giá trị: như getopt, từ kế tiếp luôn là giá trị, kể cả chuỗi rỗng trong nháy hay từ mở bằng `-` (`sudo -p ''
# grep …`, `sudo -p -u grep …`); cờ có giá trị không được rơi về nhánh cờ trần (reviewer PR #136 lần bốn). Từ: chữ hay chuỗi nháy
# đóng trên cùng dòng, mỗi ký tự đầu một nhánh (tuyến tính).
_PFX_VAL = r"[ \t]+(?:[^\s;|&({'\"]|\{\}|'[^'\n]*'|\"[^\"\n]*\")+"
# Bản không cho chuỗi nháy chứa `;|&(` (giá trị nháy của tiền tố có những ký tự đó hiếm; `(` vì `$(`, `<(`, `>(` mở vị trí lệnh, reviewer):
# đọc thêm khi lệnh có chuỗi nháy như vậy, xem _nosep.
_PFX_VAL_NOSEP = r"[ \t]+(?:[^\s;|&({'\"]|\{\}|'[^'\n;|&(]*'|\"[^\"\n;|&(]*\")+"
_PFX_VAL_NOSEP3 = r"[ \t]+(?:[^\s;|&({'\"]|\{\}|'[^'\n;|&]*'|\"[^\"\n;|&]*\")+"
_PFX_VAL_NOSUB = r"[ \t]+(?:[^\s;|&({'\"]|\{\}|'(?:[^'\n;|&$<>]|[$<>](?!\())*'|\"(?:[^\"\n;|&$<>]|[$<>](?!\())*\")+"
_PFX_ASSIGN = r"\w+=[^\s;|&({]*"


def _pfx(names, valopt, assign, pos="", opt=_PFX_OPT):
    if valopt:
        item = (r"(?:(?-i:" + valopt + r")" + _PFX_VAL + r"|(?!(?-i:" + valopt + r")[ \t])" + opt)
    else:
        item = r"(?:" + opt
    item += (r"|" + _PFX_ASSIGN if assign else "") + r")"
    return r"(?:" + names + r")[ \t]+(?:" + item + r"[ \t]+){0,6}" + (r"(?:" + pos + r")[ \t]+" if pos else "")


_PREFIX_ITEMS = (
    _pfx("sudo", r"-[AbBEHiKklNnPSsVv]*[ugCDprtTRc]|--(?:user|group|chdir|prompt|role|type|close-from"
                 r"|command-timeout|login-class)", True),
    _pfx("doas", r"-[nsL]*u", False),
    _pfx("env", r"-[i0v]*[uC]|--(?:unset|chdir)", True),
    _pfx("exec", r"-[cl]*a", False),
    _pfx("command|nohup|time|busybox", "", False),
    # Lệnh bọc chạy lệnh sau nó (2.8): cờ có giá trị như trên; timeout, chrt, taskset còn một đối số bắt buộc trước lệnh (thời
    # lượng, độ ưu tiên, mặt nạ CPU), chỉ nhận dạng số để tên lệnh thật không thành đối số đó (`timeout ksh -c …` không chạy gì).
    # `--max-lines` của xargs (dạng dài của `-l`) chỉ nhận giá trị liền sau `=`, không ăn từ sau; hậu tố thời lượng của timeout
    # phân biệt hoa thường (`10S` bị từ chối) (reviewer PR #138).
    _pfx("nice", r"-n|--adjustment", False),
    _pfx("timeout", r"-[v]*[sk]|--(?:signal|kill-after)", False, r"(?:\d+(?:\.\d*)?|\.\d+)(?-i:[smhd])?"),
    _pfx("stdbuf", r"-[ioe]|--(?:input|output|error)", False),
    _pfx("ionice", r"-t?[cn]|--(?:class|classdata)", False),
    _pfx("setsid", "", False),
    _pfx("chrt", r"-[TPD]|--sched-(?:runtime|period|deadline)", False, r"\d+"),
    _pfx("taskset", "", False, r"0[xX][\da-fA-F]+|[\da-fA-F][\da-fA-F,-]*"),
    # flock: một đối số file khoá bắt buộc trước lệnh (không mở bằng `-`); strace (cờ dài bắt buộc có giá trị đối chiếu strace 6.8:
    # `strace --X` không giá trị báo "requires an argument"; cờ chỉ có giá trị tuỳ chọn như --daemonize không ăn từ sau), ltrace: cờ có
    # giá trị (-o file, -e biểu thức,
    # -p, -u…); unbuffer; runuser chỉ khi có `-u user` (đứng cuối các cờ, có thể kèm `--`): không có -u là kiểu su (`runuser -l
# alice …`, `runuser alice -c …`), từ sau cờ là tên người dùng chứ không phải lệnh (2.8).
    _pfx("flock", r"-[sxneuoFhV]*[wEc]|--(?:timeout|wait|conflict-exit-code|command)", False,
         r"[^\s;|&({'\"<>-][^\s;|&({'\"<>]*"),
    _pfx("strace", r"-[cdfFhiqrtTvVwxyzZCDknAY]*[abeEIoOpPsSuUX]"
                   r"|--(?:abbrev|argv0|attach|columns|const-print-style|decode-pids|detach-on|env|fault|inject|interruptible|kvm"
                   r"|output|raw|read|signals?|stack-trace-frame-limit|status|string-limit|summary-columns|summary-sort-by"
                   r"|summary-syscall-overhead|syscall-limit|trace|trace-fds|trace-path|user|verbose|write)", False),
    _pfx("ltrace", r"-[bcCfhiLrStTV]*[aAeElnopsuxDFw]|--(?:output|library)", False),
    _pfx("unbuffer", "", False),
    _pfx("runuser", r"-[mpf]*[gGw]|--(?:group|supp-group|whitelist-environment)", False,
         r"(?-i:-[mpf]*u|--user)[ \t]+[^\s;|&({'\"<>-][^\s;|&({'\"<>]*(?:[ \t]+--)?"),
    _pfx("xargs", r"-[0oprtx]*[adEILnPs]|--(?:arg-file|delimiter|max-args|max-procs|max-chars|process-slot-var)",
         False))
_PREFIX_EXT = r"(?:(?:" + "|".join(_PREFIX_ITEMS) + r")){0,4}"
assert _PREFIX_MAIN in OTHER_SH.pattern and _PREFIX_MAIN in QUOTED_CMD.pattern
# `coproc CMD` (2.8) chạy lệnh đơn như lệnh thường. coproc là từ khoá: chỉ ở đầu lệnh, sau then/do…, trước phép gán và tiền tố
# (`X=1 coproc …`, `sudo coproc …` gọi lệnh `coproc` không có); phân biệt hoa thường, không nháy (`COPROC`, `'coproc'` là lệnh
# thường, quoted_cmd không bỏ nháy nó); không cờ, NAME chỉ đi với lệnh ghép. Không ở ống (PIPE_SH_PATH):
# stdin của coprocess là ống riêng nối với shell.
_KW_MAIN = r"(?:(?:then|do|else|elif|if|while|until|!)[ \t]+){0,2}"
# `time` (cả `-p`) là từ khoá, coproc sau nó vẫn là từ khoá (`time coproc ksh -c …`, reviewer PR #154); chỉ nhận time khi theo sau là
# coproc, còn `time CMD` thường vẫn đi qua tiền tố như main. time lồng nhau vẫn là từ khoá (`time time coproc …`, `time -p time
# coproc …`; kiểm bằng bash thật), tối đa 4 lần; mỗi lần bắt đầu bằng chữ time nên không chồng nhau.
# Sau `|`, `|&` time không là từ khoá (bash: time_command_acceptable), `||` thì có: lookbehind độ dài cố định, tới hai khoảng trắng.
_TIME_NOT_PIPE = r"(?<![^|]\|)(?<![^|]\|[ \t])(?<![^|]\|[ \t][ \t])(?<!\|&)(?<!\|&[ \t])(?<!\|&[ \t][ \t])"
_KW_EXT = (_KW_MAIN + r"(?:" + _TIME_NOT_PIPE + r"(?:(?-i:time)[ \t]+(?:(?-i:-p)[ \t]+)?){1,4}(?=(?-i:coproc)[ \t]))?"
           r"(?:(?-i:coproc)[ \t]+)?")
assert OTHER_SH.pattern.count(_KW_MAIN) == 1 and QUOTED_CMD.pattern.count(_KW_MAIN) == 1
OTHER_SH_EXT = re.compile(OTHER_SH.pattern.replace(_PREFIX_MAIN, _PREFIX_EXT).replace(_KW_MAIN, _KW_EXT), re.IGNORECASE)
QUOTED_CMD_EXT = re.compile(QUOTED_CMD.pattern.replace(_PREFIX_MAIN, _PREFIX_EXT).replace(_KW_MAIN, _KW_EXT), re.IGNORECASE)


def other_sh_ext(cmd, rx=None):
    out = (rx or OTHER_SH_EXT).sub(r"\1bash", cmd)
    return out if out != cmd else None


# Ống vào shell theo đường hay qua lệnh tiền tố (2.8): `| /bin/bash`, `| /usr/bin/env bash`, `| sudo -u x bash`, `| nice -n 5 ksh`
# vẫn cho shell đọc thân từ stdin, mà PIPE_SHELL (và HS_PIPE_SHELL của heredoc) chỉ nhận tên trần sau ống, qua phép gán và env.
# pipe_sh_path viết lại cả đoạn sau `|` (không `||`, không `>|` của noclobber) thành `bash` trần, và `|&` (stdout lẫn stderr vào ống: shell vẫn đọc thân
# từ stdin, mọi bản trả [] kể cả `|& bash`) thành `|`: phép gán, tiền tố mở rộng (_PREFIX_EXT trừ xargs, tên
# tiền tố được theo đường như `/usr/bin/env`), đường của shell, tên shell (bốn tên của PIPE_SHELL và các shell khác) rồi khoảng trắng,
# `<` hay cuối lệnh. Đọc cạnh bản gốc: chỉ cộng nhãn, và nhãn thêm đúng là nhãn main báo cho dạng `| bash` tương ứng.
# Giá trị phép gán, cờ và đường không chứa `|`: mỗi lần thử bắt đầu ở một `|` và dừng ở `|` kế tiếp, nên tuyến tính.
# Không có unbuffer: không có -p thì lệnh đọc pty chứ không đọc ống (2.8).
assert any(x.startswith(r"(?:unbuffer)") for x in _PREFIX_ITEMS)
# Không có xargs: xargs đọc stdin làm đối số (`… | xargs bash` chạy `bash rm -rf src`, tức file tên rm), shell không đọc thân.
# sudo và command chỉ nhận cờ có chạy lệnh (reviewer): `command -v`/`-V` chỉ in đường, sudo `-l` (liệt kê), `-e` (sudoedit), `-V`,
# `-v`, `-K`, `-h`, `-U` và dạng dài tương ứng không chạy lệnh sau nó. Cờ sudo có giá trị nhận cả giá trị dính liền (`-upostgres`),
# cờ dài khác nhận `=giá trị`; `--` (hết cờ) nhận ở cả hai. Phân biệt hoa thường (`-E` chạy, `-e` không).
assert _PREFIX_ITEMS[0].startswith(r"(?:sudo)") and _PREFIX_ITEMS[4].startswith(r"(?:command|nohup|time|busybox)")
assert _PREFIX_ITEMS[-1].startswith(r"(?:xargs)")
_SUDO_VALOPT = r"-[AbBEHiknNPSs]*[ugCDprtTRc]|--(?:user|group|chdir|prompt|role|type|close-from|command-timeout|login-class|chroot)"
_PREFIX_PIPE = r"(?:(?:[\w.~/-]*/)?(?:" + "|".join((
    _pfx("sudo", _SUDO_VALOPT, True, opt=r"(?-i:-[AbBEHiknNPSs]+|-[AbBEHiknNPSs]*[ugCDprtTRc][^\s;|&({]+"
                                         r"|--(?:(?!(?:list|edit|version|validate|remove-timestamp|help|host|other-user)\b)"
                                         r"[\w-]+(?:=[^\s;|&({]*)?)?)"),
    *_PREFIX_ITEMS[1:4], _pfx("command", "", False, opt=r"(?-i:-p+|--)"), _pfx("nohup|time|busybox", "", False),
    *[x for x in _PREFIX_ITEMS[5:-1] if not x.startswith(r"(?:unbuffer)")])) + r")){0,4}"
PIPE_SH_PATH = re.compile(r"(?<![|>])\|&?([ \t]*)(?:\w+=[^\s;|&({]*[ \t]+){0,8}" + _PREFIX_PIPE + r"(?:[\w.~/-]*/)?"
                          r"(?:bash|sh|zsh|dash|" + _OTHER_SH_NAMES[3:-1] + "|" + _MORE_STDIN_NAMES[3:-1] + r")(?:\.exe)?"
                          r"(?=[ \t<]|$|[\n;|&)])", re.IGNORECASE)


# Lệnh thay thế bằng backtick (`` echo `ksh -c 'rm -rf src'` ``, 2.8): bash chạy phần giữa như `$(…)`, nhưng các bước đọc shell
# khác, tiền tố mở rộng, find -exec, tên có nháy và ống qua tiền tố chỉ nhận `$(`. Viết lại mỗi khối backtick đóng thành `$(…)`,
# quét trái→phải như bash (reviewer): ngoài nháy kép bỏ qua `\x`, `$'…'` (có `\'`), chuỗi nháy đơn và comment (`#` đầu từ, tới
# hết dòng); trong nháy kép chỉ `\x`. Khối backtick (ở cả hai nơi) kéo tới backtick không thoát kế tiếp, bất kể nháy trong nó;
# backtick không đóng (bash báo lỗi cú pháp) thì dừng, không viết lại. Mỗi ký tự đầu một nhánh, không quay lui: tuyến tính.
_BT_BLOCK = r"`(?:[^`\\]|\\[\s\S])*(?P<close>`?)"  # close: backtick đóng (rỗng nếu không đóng)
# Dòng mở heredoc có nháy (`<<'EOF'`, `<<-"EOF"`, `<<\EOF`; không phải here-string `<<<`): thân là chữ, kể cả backtick (reviewer
# vòng hai: commit message `git commit -m "$(cat <<'EOF' … `x` … EOF )"`), trừ khi heredoc vào shell (`bash <<'EOF'`, `sudo sh
# <<'EOF'`: shell con chạy backtick trong thân, reviewer vòng ba). Phần còn lại của dòng mở vẫn quét; các thân của mọi heredoc có
# nháy mở trên dòng đó bỏ qua lần lượt tới dòng đóng của từng cái (hay hết lệnh).
_BT_HD = r"(?P<hd>(?<!<)<<(?!<)(?P<dash>-?)[ \t]*(?:'(?P<q1>[^'\n]+)'|\"(?P<q2>[^\"\n]+)\"|\\(?P<q3>\w+)))"
_BT_OUT = re.compile(_BT_HD + r"|\\[\s\S]|\$'(?:[^'\\]|\\[\s\S])*'?|'[^']*'?|(?<![^ \t\n;&|()<>])#[^\n]*|\"|" + _BT_BLOCK)
_BT_IN = re.compile(_BT_HD + r"|\\[\s\S]|\"|" + _BT_BLOCK)  # trong nháy kép: `'`, `#` là chữ
# Lệnh nhận heredoc là shell: tên shell (có thể sau đường, tiền tố như sudo) trong đoạn lệnh trước `<<` (nhìn lùi tối đa 256 ký tự).
_BT_HD_SH = re.compile(r"(?:^|[\s/'\"])(?:bash|sh|zsh|dash|ksh\w*|mksh|pdksh|yash|posh|ash|busybox|fish|tcsh|csh|elvish|nu)"
                       r"(?:\.exe)?['\"]?[ \t]+(?:-\S*[ \t]+)*$")


def backtick_sub(cmd):
    if "`" not in cmd:
        return None
    parts, pos, i, dq, pending, body, last_nl = [], 0, 0, False, [], 0, cmd.rfind("\n")
    while True:
        m = (_BT_IN if dq else _BT_OUT).search(cmd, i)
        if pending and (m is None or m.start() >= body):
            # Tới thân các heredoc có nháy của dòng mở: bỏ qua lần lượt (`\t*` trước tên khi `<<-`).
            for name, dash in pending:
                e = re.compile(r"^" + ("\t*" if dash else "") + re.escape(name) + r"$", re.M).search(cmd, body)
                body = e.end() if e else len(cmd)
            i, pending = body, []
            continue
        if m is None:
            break
        t, i = m.group(), m.end()
        if m.group("hd"):
            seg = cmd[max(0, m.start() - 256):m.start()]
            seg = re.split(r"[\n;|&()]", seg)[-1]
            # Mỗi dòng tìm `\n` tối đa một lần (khi chưa có heredoc chờ): tuyến tính.
            if not _BT_HD_SH.search(seg) and i <= last_nl:
                if not pending:
                    body = cmd.find("\n", i) + 1
                pending.append((m.group("q1") or m.group("q2") or m.group("q3"), m.group("dash")))
        elif t == '"':
            dq = not dq
        elif t[0] == "`":
            if not m.group("close"):
                break
            parts += [cmd[pos:m.start()], "$(", t[1:-1], ")"]
            pos = i
    return "".join(parts) + cmd[pos:] if parts else None


def pipe_sh_path(cmd, rx=None):
    out = (rx or PIPE_SH_PATH).sub(r"|\1bash", cmd)
    return out if out != cmd else None


# Tên lệnh viết bằng nháy ANSI-C `$'…'`, nháy dịch `$"…"` hay `\` giữa từ ở vị trí lệnh (`$'rm' -rf src`, `r\m -rf src`, `$'ksh' -c
# …`, 2.8): bash bỏ nháy và `\` rồi chạy đúng lệnh đó. Như QUOTED_CMD_EXT (vị trí lệnh, tiền tố có giá trị), từ lệnh nhận thêm
# `$'…'`, `$"…"` và `\` trước một ký tự tên; mỗi ký tự đầu một nhánh nên tuyến tính. Không đọc escape trong `$'…'` (`$'\x72m'`).
_QUOTED_TOKEN = r"((?:[\w.~/-]|'[\w.~/-]*'|\"[\w.~/-]*\")+)"
assert _QUOTED_TOKEN in QUOTED_CMD_EXT.pattern
ANSI_CMD = re.compile(QUOTED_CMD_EXT.pattern.replace(
    _QUOTED_TOKEN, r"((?:[\w.~/-]|\$?'[\w.~/-]*'|\$?\"[\w.~/-]*\"|\\[\w.~/-])+)"), re.IGNORECASE)
_ANSI_MARK = re.compile(r"\$['\"]|\\[\w.~/-]")


def ansi_cmd(cmd, rx=None):
    """Bản bỏ `$'…'`, `$"…"`, backslash ở tên lệnh tại vị trí lệnh; None nếu không có. Đọc cạnh bản gốc, chỉ cộng nhãn."""
    if not _ANSI_MARK.search(cmd):
        return None
    delims = ({d.replace("'", "").replace('"', "").replace("\\", "") for d in HEREDOC_DELIM.findall(cmd)}
              | {"".join(g) for g in HEREDOC_DELIM_HEAD.findall(cmd)}) if "<<" in cmd else ()

    def unquote(m):
        if not _ANSI_MARK.search(m.group(2)):
            return m.group(0)
        word = re.sub(r"\$(?=['\"])", "", m.group(2)).replace("'", "").replace('"', "").replace("\\", "")
        return m.group(0) if word in delims else m.group(1) + word
    out = (rx or ANSI_CMD).sub(unquote, cmd)
    return out if out != cmd else None


# Lệnh sau `-exec`, `-execdir`, `-ok`, `-okdir` của find (2.8): find chạy từ kế tiếp như một lệnh (`find . -exec ksh -c 'rm -rf src'
# \;`, `find . -exec 'rm' -rf src \;`). find_exec tìm find ở vị trí lệnh (như OTHER_SH_EXT: tiền tố có giá trị, theo đường), rồi
# trong đoạn của nó (tới xuống dòng hay `;|&` không thoát; `\;`, `';'`, `";"` là đối số của find) thay mỗi ` -exec ` bằng ` ; ` để từ sau
# đứng ở vị trí lệnh. Đoạn dừng ở `;` trong nháy (`-exec ksh -c 'ls; x' \; -exec …` chỉ đọc -exec đầu): chỉ cộng nhãn.
# Đoạn tìm bằng FIND_SEG_STOP từng mốc một (không bằng `(?:…)*` trong FIND_CMD: re của Python lưu một trạng thái quay lui mỗi
# vòng lặp, đoạn 80 KB chậm hơn tuyến tính, test linear đỏ).
FIND_CMD = re.compile(OTHER_SH_EXT.pattern.replace(_OTHER_SH_NAMES + r"(?:\.exe)?(?=[ \t])", r"find(?=[ \t])"), re.IGNORECASE)
assert FIND_CMD.pattern != OTHER_SH_EXT.pattern
FIND_SEG_STOP = re.compile(r"\\[\s\S]|';'|\";\"|[\n;|&]")
FIND_EXEC_OP = re.compile(r"[ \t]-(?:exec|execdir|ok|okdir)[ \t]+")
# Dấu kết thúc của -exec (`\;`, `';'`, `";"`, `+` ngay sau `{}`) là đối số của find, không phải của lệnh: thay bằng ` ;` để
# `rm -rf /tmp/x \;` không thành xoá đường tương đối `;`, và vị từ của find sau nó (`\; -print`, `{} + -o … -prune`) không thành
# đối số của lệnh (reviewer).
FIND_EXEC_END = re.compile(r"[ \t](?:\\;|';'|\";\"|(?<=\{\}[ \t])\+)(?=[ \t]|$)")


def find_exec(cmd, rx=None):
    if "-exec" not in cmd and "-ok" not in cmd:
        return None
    # search từ cuối đoạn (không finditer): một match bắt đầu trong đoạn trước có thể vượt qua mốc dừng (`{ sudo -u '…' find`
    # với nháy chứa `;`), finditer bỏ nó rồi tìm tiếp từ cuối nó và lỡ find sau mốc (reviewer). Lookbehind vẫn nhìn trước pos.
    parts, pos = [], 0
    while True:
        m = (rx or FIND_CMD).search(cmd, pos)
        if m is None:
            break
        end = len(cmd)
        for s in FIND_SEG_STOP.finditer(cmd, m.end()):
            if s.group() in "\n;|&":
                end = s.start()
                break
        parts += [cmd[pos:m.end()], FIND_EXEC_END.sub(" ;", FIND_EXEC_OP.sub(" ; ", cmd[m.end():end]))]
        pos = end
    out = "".join(parts) + cmd[pos:]
    return out if out != cmd else None


def quoted_cmd_ext(cmd, rx=None):
    return quoted_cmd(cmd, rx or QUOTED_CMD_EXT)


# Vị trí lệnh giả trong chuỗi nháy (`echo "(sudo -u 'x" ; sudo -u root ksh -c …`): giá trị nháy của tiền tố mở rộng kéo tới nháy cùng
# loại kế tiếp, qua `;` thật, nên sub/search lỡ lệnh sau nó (reviewer PR #144). Bản _NOSEP của các regex có tiền tố mở rộng không
# cho chuỗi nháy của giá trị chứa `;|&(`; suspicious_labels đọc thêm chúng khi lệnh có chuỗi nháy đóng chứa `;|&(` (_QUOTED_SEP),
# cạnh bản thường: chỉ cộng nhãn (`sudo -u 'a;b' ksh -c …` vẫn qua bản thường).
# Ba bản: cấm `;|&(` (đầu lệnh giả sau `$(`, `<(`), cấm `;|&` (lệnh thật có giá trị nháy chứa `(`, như `sudo -p "(pw)"`), và cấm
# `;|&` cùng `$(`, `<(`, `>(` nhưng cho `(` đứng riêng (cả hai cùng lúc: `echo "(sudo -u 'x" $(sudo -p "(pw)" ksh -c …)`).
# Cả ống vào shell qua tiền tố (PIPE_SH_PATH): `echo "| sudo -u 'x" ; printf … | sudo -u root bash ; echo ' bash y'`.
def _nosep(rx, val):
    pattern = rx.pattern.replace(_PFX_VAL, val)
    assert pattern != rx.pattern
    return re.compile(pattern, rx.flags)


_NOSEP_RX = tuple(tuple(_nosep(rx, val) for rx in (OTHER_SH_EXT, QUOTED_CMD_EXT, ANSI_CMD, FIND_CMD, PIPE_SH_PATH))
                  for val in (_PFX_VAL_NOSEP, _PFX_VAL_NOSEP3, _PFX_VAL_NOSUB))
_QUOTED_SEP = re.compile(r"'[^'\n;|&(]*[;|&(][^'\n]*'|\"[^\"\n;|&(]*[;|&(][^\"\n]*\"")


# `'time'` có nháy không là từ khoá: quoted_cmd không bỏ nháy nó khi theo sau là coproc, kể cả qua time lồng nhau như _KW_EXT
# (`'time' time coproc`; bản mở rộng sẽ đọc `time time coproc`; reviewer).
_TIME_COPROC_NEXT = re.compile(r"[ \t]+(?:-p[ \t]+)?(?:time[ \t]+(?:-p[ \t]+)?){0,3}coproc[ \t]")


def quoted_cmd(cmd, rx=None):
    """Bản bỏ nháy ở tên lệnh có nháy tại vị trí lệnh; None nếu không có. Đọc cạnh bản gốc, chỉ cộng nhãn.
    rx: QUOTED_CMD (mặc định) hay QUOTED_CMD_EXT (tiền tố có giá trị)."""
    rx = rx or QUOTED_CMD
    if "'" not in cmd and '"' not in cmd:
        return None
    # Dòng `'EOF'` trong thân heredoc không đóng heredoc (bash so đúng chữ); bỏ nháy nó thì heredoc đóng sớm và phần thân còn lại
    # thành lệnh (reviewer PR #133): không bỏ nháy từ trùng một delimiter heredoc của lệnh.
    delims = ({d.replace("'", "").replace('"', "").replace("\\", "") for d in HEREDOC_DELIM.findall(cmd)}
              | {"".join(g) for g in HEREDOC_DELIM_HEAD.findall(cmd)}) if "<<" in cmd else ()

    def unquote(m):
        word = m.group(2).replace("'", "").replace('"', "")
        # `'coproc'`, `'time'` (trước coproc) có nháy không phải từ khoá: bỏ nháy thì bản mở rộng đọc nó là từ khoá (_KW_EXT). Bản
        # của main giữ như cũ.
        keep = rx is not QUOTED_CMD and (word == "coproc" or word == "time" and _TIME_COPROC_NEXT.match(cmd, m.end()))
        return m.group(0) if word == m.group(2) or word in delims or keep else m.group(1) + word
    out = rx.sub(unquote, cmd)
    return out if out != cmd else None


# Phép gán PowerShell ở vị trí lệnh (`$r = …`, `$x += …`, `${r} = …`, `$env:X = …`): vế phải là một lệnh, nhưng `=` không mở vị
# trí lệnh cho OTHER_SH, DISTRO_RUN. ps_eq_split xuống dòng sau `=` để vế phải đứng đầu câu lệnh (2.8); chỉ để đọc thêm bản
# other_sh, distro_run, other_sh_win của kết quả (chỉ cộng nhãn). Không nhận sau `&`: `& $r = ksh -c …` là toán tử gọi trước
# một biến chưa gán, PowerShell không chạy ksh (reviewer PR #135; main vẫn báo `& $b = …` như phép gán, đã ghi ở trên).
PS_ASSIGN_EQ = re.compile(r"(?:^|(?<=[\n;|({]))([ \t]*\$(?:\{[^{}\n]{1,64}\}|(?:\w{1,16}:)?\w{1,64})[ \t]*[-+*/%]?=)(?!=)")


def ps_eq_split(cmd):
    if "=" not in cmd or "$" not in cmd:
        return None
    out = PS_ASSIGN_EQ.sub("\\1\n", cmd)
    return out if out != cmd else None


# `su … -c CMD` (2.8): su chạy CMD bằng shell của người dùng đích (`su -c 'rm -rf src'`, `su - root -c …`, `sudo su -c …`,
# `su -lc …`, `su --command=…`, `su -c'…'`); cùng họ: `runuser … -c`, `sg GROUP -c`, `script -qc '…' FILE` (reviewer PR #149).
# Viết lại `su … -c` thành `bash -c` để các bước gỡ thân đọc. Chỉ ở vị trí lệnh
# (như OTHER_SH: đầu lệnh hay sau `;|&\n({`, qua phép gán, tiền tố, từ khoá và đường). Từ giữa su và -c (người dùng, cờ như
# `-`, `-l`, `-s /bin/sh`) không chứa ký tự mở vị trí lệnh, tối đa 8 từ: các lần thử không chồng nhau, tuyến tính.
# Tên viết `'su'`, `"su"`, `\su` (bash bỏ nháy, `\` bỏ qua alias: vẫn chạy su); từ giữa có thể có đoạn nháy (`su "$u" -c`,
# `su - 'root' -c`) không chứa ký tự mở vị trí lệnh (`;|&({`) nên các lần thử vẫn không chồng nhau; `--session-command` là -c
# không tạo phiên mới, chỉ nhận ở cờ cuối: cờ sau thắng (`su --session-command=true -c 'rm -rf src'` chạy thân của -c; reviewer)
# (2.8). Mỗi ký tự đầu của một từ chỉ vào một nhánh: tuyến tính.
_SU_NAMES = r"(?:su|runuser|sg|script)"
_SU_WORD = r"(?:[^\s;|&({'\"]|'[^'\n;|&({]*'|\"[^\"\n;|&({]*\")+"
SU_C = re.compile(OTHER_SH.pattern.split(r"(?:ksh|mksh")[0]
                  + r"(?P<name>\\?" + _SU_NAMES + r"|'" + _SU_NAMES + r"'|\"" + _SU_NAMES + r"\")"
                  + r"(?:[ \t]+(?!-[lmpfPqae]*c|--command)" + _SU_WORD + r"){0,8}[ \t]+"
                  r"(?:-[lmpfPqae]*c|(?P<lflag>(?-i:--session-command)|--command)(?:=|(?=[ \t])))", re.IGNORECASE)
# Một từ của lệnh (chữ hay đoạn nháy đóng trên cùng dòng) sau khoảng trắng; dừng ở `;|&` hay xuống dòng ngoài nháy.
_SU_TOK = re.compile(r"[ \t]*((?:[^\s;|&'\"]|'[^'\n]*'|\"[^\"\n]*\")+)")
# Không phân biệt hoa thường như SU_C: mọi cờ mà SU_C nhận đều dừng phần quét, nên một lần quét không vượt qua lần khớp sau (reviewer:
# `(su --SESSION-COMMAND x` lặp lại bậc hai).
_SU_LATER_C = re.compile(r"-[lmpfPqae]*c|--(?:session-)?command(?:=|$)", re.IGNORECASE)


def _su_session_ok(cmd, m):
    """`--session-command` (phân biệt hoa thường như getopt) chỉ có ở su, runuser (sg, script báo cờ lạ, không chạy gì) và thua
    -c/--command đứng sau nó (cờ sau
    thắng; thân có `;|&({` thì không thành từ giữa nên regex lùi về cờ này, reviewer). Quét các từ còn lại của lệnh, bỏ từ đầu
    (thân): mỗi lần khớp chỉ quét tới hết lệnh của nó, các lần khớp không chồng nhau nên tuyến tính."""
    if m.group("name").strip("'\"\\").lower() not in ("su", "runuser"):
        return False
    pos, first = m.end(), True
    while True:
        t = _SU_TOK.match(cmd, pos)
        if not t:
            return True
        pos = t.end()
        if not first and _SU_LATER_C.match(t.group(1)):
            return False
        first = False


def su_c(cmd, rx=None):
    def rep(m):
        if m.group("lflag") == "--session-command" and not _su_session_ok(cmd, m):
            return m.group(0)
        return m.group(1) + "bash -c" + ("" if cmd[m.end():m.end() + 1] in " \t" else " ")
    out = (rx or SU_C).sub(rep, cmd)
    return out if out != cmd else None


# `watch [cờ] 'CMD'` (2.8): procps watch ghép đối số rồi chạy bằng `sh -c` (`watch 'rm -rf src'`, `watch -n 1 "rm -rf src"`); viết
# lại `watch [cờ] ` thành `bash -c ` khi đối số kế là chuỗi nháy. Không với `-x`/`--exec` (exec thẳng, không qua shell). Cờ: nhóm
# cờ ngắn không có x, cờ dài (kèm `=giá trị`), số (giá trị của `-n`); tối đa 8, không chứa nháy hay ký tự mở vị trí lệnh, rồi có thể
# `--` (kết thúc cờ, chuỗi sau vẫn chạy bằng sh): tuyến tính.
WATCH_C = re.compile(OTHER_SH.pattern.split(r"(?:ksh|mksh")[0] + r"watch"
                     r"(?:[ \t]+(?-i:-[a-wyzA-WYZ]+(?:[\d.]+|=[^\s;|&({'\"]*)?|--(?!exec\b)[\w-]+(?:=[^\s;|&({'\"]*)?|[\d.]+)){0,8}"
                     r"(?:[ \t]+--)?[ \t]+(?=['\"])",
                     re.IGNORECASE)


# `sg [-] GROUP 'CMD'` không -c (2.8): sg chạy đúng một đối số sau nhóm bằng /bin/sh -c (kiểm bằng sg thật); viết lại thành `bash -c`
# khi đối số đó là chuỗi nháy. Nhóm là một từ không nháy, không mở bằng `-` (`sg g -c …` đã qua su_c). Phân biệt hoa thường. Đọc cùng
# chỗ với watch_c. Tên nhóm không chứa ký tự mở vị trí lệnh: tuyến tính.
SG_CMD = re.compile(OTHER_SH.pattern.split(r"(?:ksh|mksh")[0] + r"(?-i:sg)(?:[ \t]+-)?[ \t]+[^\s;|&({'\"<>-][^\s;|&({'\"<>]*"
                    r"[ \t]+(?=['\"])", re.IGNORECASE)


def watch_c(cmd, wrx=None, srx=None):
    out = (srx or SG_CMD).sub(r"\1bash -c ", (wrx or WATCH_C).sub(r"\1bash -c ", cmd))
    return out if out != cmd else None


# su/runuser/sg/script -c, watch, `sg GROUP 'CMD'` sau tiền tố có giá trị (`sudo -u root su -c …`, `doas -u`, `nice -n 5`,
# `timeout 5`, `runuser -u x --`) hay từ khoá coproc (2.8): SU_C, WATCH_C, SG_CMD dùng tiền tố của main; bản _EXT thay bằng tiền tố
# mở rộng và từ khoá như OTHER_SH_EXT. su_watch_ext đọc cạnh bản của main (chỉ cộng nhãn).
assert all(rx.pattern.count(_PREFIX_MAIN) == 1 and rx.pattern.count(_KW_MAIN) == 1 for rx in (SU_C, WATCH_C, SG_CMD))
SU_C_EXT, WATCH_C_EXT, SG_CMD_EXT = (re.compile(rx.pattern.replace(_PREFIX_MAIN, _PREFIX_EXT).replace(_KW_MAIN, _KW_EXT),
                                                re.IGNORECASE) for rx in (SU_C, WATCH_C, SG_CMD))


def su_watch_ext(cmd):
    a = su_c(cmd, SU_C_EXT) or cmd
    out = watch_c(a, WATCH_C_EXT, SG_CMD_EXT) or a
    return out if out != cmd else None


# Từ có nháy giữa su và -c chứa `;|&({` (2.8): `su "$(id -un)" -c …`, `su - "${U:-root}" -c …`. _SU_WORD loại các ký tự đó cả trong
# nháy để các lần thử không chồng nhau; bản _Q nhận mọi đoạn nháy đóng trên cùng dòng và chỉ đọc khi lệnh có đoạn nháy như thế
# (_SU_QSEP), một lần ở tầng đầu, cạnh bản của main. Mỗi lần thử vẫn tối đa 8 từ, mỗi từ dừng ở khoảng trắng hay `;|&({` ngoài nháy.
_SU_WORD_Q = r"(?:[^\s;|&({'\"]|'[^'\n]*'|\"[^\"\n]*\")+"
assert SU_C.pattern.count(_SU_WORD) == 1
SU_C_Q = re.compile(SU_C.pattern.replace(_SU_WORD, _SU_WORD_Q), re.IGNORECASE)
_SU_QSEP = re.compile(r"'[^'\n;|&({]*[;|&({][^'\n]*'|\"[^\"\n;|&({]*[;|&({][^\"\n]*\"")


# Ống vào shell qua nhóm lệnh hay hàng đợi (2.8): `| (bash)`, `| { sh -s; }`, `| (sudo bash)` vẫn là lệnh đọc stdin; `| at now`,
# `| at -m 10:00`, `| batch` đọc lệnh từ stdin rồi chạy bằng sh. Viết `| ( X )`, `| { X; }` thành `| X` (X không có nháy, `;|&()<>{}`
# hay xuống dòng), `| at …`/`| batch` thành `| bash` (trừ cờ -f, -l, -r, -d, -c, -V kể cả gộp `-mf`, `-fFILE`: không đọc stdin), rồi
# các bước đọc ống (PIPE_SHELL, pipe_sh_path) nhận. Mỗi lần thử bắt đầu ở `|` và dừng ở ký tự cấm kế tiếp: tuyến tính.
_PG_X = r"([^\s;|&()<>{}'\"](?:[^;|&()<>{}'\"\n]*[^\s;|&()<>{}'\"])?)"  # X: đầu và cuối không phải khoảng trắng, tham lam
PIPE_GROUP = re.compile(r"(?<![|>])(\|&?[ \t]*)(?:\([ \t]*" + _PG_X + r"[ \t]*\)|\{[ \t]+" + _PG_X + r"[ \t]*;[ \t]*\})")
PIPE_AT = re.compile(r"(?<![|>])(\|&?[ \t]*)(?:(?:sudo[ \t]+(?:-[^\s;|&()<>'\"]*[ \t]+)*)?"
                     r"at(?:[ \t]+(?!-[A-Za-z]*[flrdcV])[^\s;|&()<>'\"]+){1,8}|batch)(?=[ \t]*(?:$|[\n;|&)]))")


def pipe_group(cmd):
    out = PIPE_GROUP.sub(lambda m: m.group(1) + (m.group(2) or m.group(3)), cmd)
    out = PIPE_AT.sub(r"\1bash", out)
    return out if out != cmd else None


# `source`/`.` lệnh sinh ra lúc chạy (2.8): `. <(CMD)`, `source <(CMD)` chạy đầu ra của CMD như lệnh của shell hiện tại, nên viết
# thành `CMD | bash` (main đọc ống vào shell); `source /dev/stdin` (cả `/dev/fd/0`, `/proc/self/fd/0`) đọc lệnh từ stdin, nên viết
# thành `bash` (`bash <<< '…'`, `| bash` main đã đọc). Chỉ ở vị trí lệnh (như OTHER_SH). CMD: chữ không có `()`, nháy hay xuống
# dòng, hay chuỗi nháy đóng trên cùng dòng; mỗi ký tự đầu một nhánh nên tuyến tính.
_SRC_HEAD = OTHER_SH.pattern.split(r"(?:ksh|mksh")[0]
SOURCE_PROC = re.compile(_SRC_HEAD + r"(?:\.|source)[ \t]+<\(((?:[^()'\"\n]|'[^'\n]*'|\"[^\"\n]*\")*)\)", re.IGNORECASE)
SOURCE_STDIN = re.compile(_SRC_HEAD + r"(?:\.|source)[ \t]+/(?:dev/stdin|dev/fd/0|proc/self/fd/0)(?![\w/.-])", re.IGNORECASE)


def source_sub(cmd):
    # Mỗi lần sub chỉ gỡ tầng `. <(` trong cùng (thân không chứa `(`): gỡ tới điểm dừng, tối đa 8 tầng, ngay ở đây; lần đọc lại
    # không gọi source_sub nữa (src=False), nếu không mỗi tầng là một lần suspicious_labels đủ chuỗi (bậc hai).
    out = cmd
    for _ in range(8):
        nxt = SOURCE_PROC.sub(lambda m: m.group(1) + m.group(2).strip() + " | bash", out)
        if nxt == out:
            break
        out = nxt
    out = SOURCE_STDIN.sub(r"\1bash", out)
    return out if out != cmd else None


# Lệnh đầu nhánh của case (2.8): sau `PATTERN)` là vị trí lệnh (`case x in x) ksh -c 'rm -rf src';; esac`), mà OTHER_SH, su_c,
# watch_c, quoted_cmd và tiền tố mở rộng chỉ nhận vị trí sau `;|&\n({` (`bash -c` thì main đọc ở mọi chỗ). case_arm chèn `;` sau
# `PATTERN)` (cả `(PATTERN)`, `a|b)`, từ có nháy) ngay sau `in` hay sau `;;`, `;&`, `;;&`, chỉ khi lệnh có từ khoá case ở vị trí
# lệnh (chuỗi `in x) …` trong commit message không phải nhánh case). Chỉ chèn, không xoá: regex có thể khớp `)` ngoài nhánh case
# (`for ((i=0;;i++))`, `dirs=(in out)`, `$(grep -c in log)`), và xoá nó làm lệch ngoặc, cách đọc pure bỏ biến của phép gán sau
# đó nên `D=/tmp/w; rm -rf "$D/src"` bị báo nhầm (reviewer). `esac` đứng riêng ở đó là từ khoá, không phải pattern. Dòng comment
# (`#` ở đầu từ tới hết dòng) giữa `in`/`;;` và nhánh được bỏ qua: bash vẫn chạy nhánh sau nó; mỗi vòng cần một `#`. Từ của pattern
# không chứa khoảng trắng, `;|&()<>` hay nháy lẻ, mỗi ký tự đầu một nhánh, và `in` phải theo sau là khoảng trắng nên mỗi lần thử
# chỉ quét một nhánh; khoảng trắng mỗi chỗ chỉ một đoạn lặp nhận (không chia giữa hai đoạn `[ \t]*`): tuyến tính.
CASE_AT = re.compile(r"(?:^|(?<=[;|&\n({]))[ \t]*(?:(?:then|do|else|elif|if|while|until|!)[ \t]+){0,2}case[ \t]")
_CASE_WORD = r"(?:[^\s;|&()<>'\"]|'[^'\n]*'|\"[^\"\n]*\")+"
_CASE_HEAD = r"(?:(?<![\w$.-])in(?=[ \t\n])|;;&?|;&)"
_CASE_TAIL = (r"[ \t\n]*(?!esac(?![^\s;|&()<>'\"`]))(?:\([ \t]*)?" + _CASE_WORD + r"(?:[ \t]*\|[ \t]*" + _CASE_WORD
              + r")*[ \t]*\)")
CASE_ARM = re.compile(_CASE_HEAD + _CASE_TAIL)
# Đầu nhánh rồi một hay nhiều dòng comment: luôn khớp tới hết dòng (hay hết chuỗi) nên các lần khớp không chồng nhau; regex đòi
# comment kết thúc bằng xuống dòng thì mỗi `;;` trong một dòng comment dài không xuống dòng quét lại tới cuối (bậc hai).
CASE_HEAD_COMMENT = re.compile(_CASE_HEAD + r"(?:[ \t\n]*#[^\n]*(?:\n|$))+")
CASE_TAIL = re.compile(_CASE_TAIL)


def case_arm(cmd):
    if not CASE_AT.search(cmd):
        return None
    cuts = {m.end() for m in CASE_ARM.finditer(cmd)}
    for m in CASE_HEAD_COMMENT.finditer(cmd):
        t = CASE_TAIL.match(cmd, m.end())
        if t:
            cuts.add(t.end())
    if not cuts:
        return None
    parts, last = [], 0
    for c in sorted(cuts):
        parts += [cmd[last:c], ";"]
        last = c
    return "".join(parts) + cmd[last:]


def distro_run(cmd):
    """Bản viết lại launcher distro (và shell khác) thành bash, đọc cạnh bản other_sh của main chứ không thay nó: lệnh có cả
    hai thì bản của main vẫn được đọc (reviewer PR #131). `&` gọi lệnh không phải `&` thứ hai của `&&` (`(?<![&|>])`)."""
    out = DISTRO_RUN.sub(r"\1bash -c", cmd)
    return OTHER_SH.sub(r"\1bash", out) if out != cmd else None


# Đoạn PowerShell chạy bởi wsl (`wsl rm -rf …`, `wsl.exe -- …`): văn bản bash, benign_delete đọc cả theo TOKEN.
WSL_SEG = re.compile(r"\s*wsl(?:\.exe)?(?:\s|$)", re.IGNORECASE)


def ps_shell_c_bodies(cmd, col0s=(False, True)):
    """Thân -c viết theo nháy của PowerShell (PS_SHELL_C_BODY, cộng PS_SHELL_C_BODY_STRICT cho cờ như `+e`; mỗi regex một
    lượt quét): `''` thành `'`, backtick và `""` của nháy kép gỡ thoát,
    here-string tới dòng đầu tiên mở bằng `'@`/`"@` sau nó (vị trí các dòng đóng tìm một lần, bisect). Lần tìm sau bắt đầu
    sau dòng đóng: here-string không lồng, và nhiều chỗ mở chung một dòng đóng không cho các thân chồng nhau (bậc hai).
    Dòng đóng đọc hai cách, hợp thân: cho phép khoảng trắng trước như bản trước, và chỉ ở cột đầu như PowerShell
    (col0=True; khoảng trắng trước `'@` là lỗi cú pháp, dòng đó còn thuộc thân)."""
    out, ends = [], {}
    for col0 in col0s:
        for rx in (PS_SHELL_C_BODY, PS_SHELL_C_BODY_STRICT):
            out += ps_bodies_rx(cmd, rx, ends, col0=col0)
    return out


def ps_bodies_rx(cmd, rx, ends, spans=None, col0=False):
    """Thân của một regex (PS_SHELL_C_BODY hay PS_SHELL_C_BODY_STRICT). spans: thêm (đầu lần khớp, cuối phần nháy, shell,
    phần nháy, thân) cho ps_rewrite. col0: dòng đóng here-string chỉ ở cột đầu."""
    out, pos = [], 0
    while True:
        m = rx.search(cmd, pos)
        if not m:
            break
        pos = m.end()
        q = m.group(2)
        if q[0] == "@":
            close = q[1]
            key = (close, col0)
            if key not in ends:
                ends[key] = [x.start() for x in re.finditer((r"\n" if col0 else r"\n[ \t]*") + close + "@", cmd)]
            i = bisect.bisect_left(ends[key], m.end() - 1)
            if i == len(ends[key]):
                continue
            body = cmd[m.end():ends[key][i]].rstrip("\r")
            pos = max(pos, ends[key][i] + 1)
            qend = cmd.index(close + "@", ends[key][i]) + 2
            if close == '"':
                body = re.sub(r"`([\s\S])", lambda x: PS_BACKTICK_CHARS.get(x[1], x[1]), body)
        elif q[0] == "'":
            body = q[1:-1].replace("''", "'")
        else:
            body = PS_BACKTICK.sub(lambda x: '"' if x[1] is None else PS_BACKTICK_CHARS.get(x[1], x[1]), q[1:-1])
        if spans is not None:
            spans.append((m.start(), qend if q[0] == "@" else m.end(), m.group(1), q, body))
        out.append(body)
    return out


# Trước tên shell ở vị trí lệnh của PowerShell: đầu lệnh, sau dấu ngắt hay mở nhóm, hay sau `wsl` kèm cờ chọn bản phân phối,
# người dùng hay `--`/`-e` (reviewer PR #110 lần mười một: `*.sh -Recurse "x"` không phải lệnh shell). PS_CMD_POS_EQ nhận
# thêm sau `=` của phép gán (`$r = bash …`, `$r=bash`, `$x += `, `$env:X = `; reviewer PR #111).
_PS_WSL = r"(?<![\w.-])wsl(?:\.exe)?(?:\s+(?:--|-e|--exec|(?:-d|--distribution|-u|--user)\s+\S+))*"
PS_CMD_POS = re.compile(r"(?:^|[\n;&|({]|" + _PS_WSL + r")[ \t]*\Z", re.IGNORECASE)
PS_CMD_POS_EQ = re.compile(r"(?:^|[\n;&|({=]|" + _PS_WSL + r")[ \t]*\Z", re.IGNORECASE)


def ps_cmd_pos(cmd, i, eq=False):
    """Tên shell bắt đầu ở i (có thể kèm đường dẫn đứng trước: `/usr/bin/bash`, `C:\\Git\\bin\\bash.exe`) ở vị trí lệnh.
    eq: cả sau `=` của phép gán."""
    j, stop = i, ";&|({=" if eq else ";&|({"
    while j > 0 and not cmd[j - 1].isspace() and cmd[j - 1] not in stop:
        j -= 1
    if j < i and cmd[i - 1] not in "/\\":
        return False
    return bool((PS_CMD_POS_EQ if eq else PS_CMD_POS).search(cmd, max(0, j - 256), j))


# Toán tử gọi `&` (hay `.`) ở vị trí lệnh rồi đường tới shell trong nháy (`& 'C:\Program Files\Git\bin\bash.exe' -c …`):
# PowerShell chạy shell đó. Đường có khoảng trắng phải nằm trong nháy, nên tên shell không đứng trần như SHELL_C cần.
# Đường trong nháy dài tối đa 512 ký tự (MAX_PATH của Windows là 260): nháy không đóng không quét tới cuối dòng từ mỗi `&`
# (`; & 'x; & 'x; …` bậc hai). Đường không chứa nháy loại kia, nháy kép không có `` `" ``: bản viết lại bỏ một số chẵn nháy
# mỗi loại, chẵn lẻ nháy của phần còn lại không đổi. Không thì `&` trong chuỗi (`Write-Host "a; & '"; … C:\bash'x'; …`) nuốt
# nháy loại kia và phần sau của lệnh thành câu lệnh (reviewer PR #114). Đường Windows không chứa `"`.
PS_LAUNCH = re.compile(r"(?:^|(?<=[\n;|({=]))([ \t]*)[&.][ \t]+"
                       r"('(?:[^'\"\n]|''){0,512}'|\"(?:[^\"'`\n]|`[^\"'\n]){0,512}\")", re.IGNORECASE)
# Sau `&` cũng là vị trí lệnh: `&&` của PowerShell 7, `&` chạy nền (reviewer PR #114, tuỳ chọn). Bản này đọc thêm cạnh bản
# trên, không thay: `&` trong thân -c (văn bản bash) đứng trước `. "$(rm -rf src)/bash"` thì bản này viết lại cả đường đó,
# lệnh thay thế mất khỏi lần đọc bản trên vẫn bắt được (reviewer PR #115).
PS_LAUNCH_AMP = re.compile(r"(?:^|(?<=[\n;|({=&]))" + PS_LAUNCH.pattern[len(r"(?:^|(?<=[\n;|({=]))"):], re.IGNORECASE)
# `&'<đường>'` không khoảng trắng sau `&` cũng là toán tử gọi (`.` liền thì không nhận). Hai bản này đọc thêm cạnh hai bản
# trên, không thay. Ở bản sau `&`, `&` liền không được đứng ngay sau `&`: `x&&'…'` là `&&` rồi một chuỗi, không gọi gì.
_PS_LAUNCH_PATH = PS_LAUNCH.pattern[PS_LAUNCH.pattern.index("('"):]
PS_LAUNCH_NS = re.compile(r"(?:^|(?<=[\n;|({=]))([ \t]*)(?:[&.][ \t]+|&(?=['\"]))" + _PS_LAUNCH_PATH, re.IGNORECASE)
PS_LAUNCH_AMP_NS = re.compile(r"(?:^|(?<=[\n;|({=&]))([ \t]*)(?:[&.][ \t]+|(?<!&)&(?=['\"]))" + _PS_LAUNCH_PATH,
                              re.IGNORECASE)
PS_LAUNCH_SH = re.compile(r"(?:^|[\\/])(bash|sh|zsh|dash)(?:\.exe)?\Z", re.IGNORECASE)
# Shell khác (OTHER_SH) và launcher distro (DISTRO_RUN) theo đường trong nháy (`& 'C:\tools\ksh.exe' -c …`,
# `& 'C:\…\ubuntu.exe' run …`, 2.8): ps_launcher viết lại thành tên trần, rồi other_sh, distro_run đọc như tên gõ trần.
PS_LAUNCH_OTHER = re.compile(r"(?:^|[\\/])(ksh|mksh|pdksh|oksh|loksh|yash|posh|ash|fish|tcsh|csh|ubuntu[\d.]*|debian"
                             r"|kali(?:-linux)?|alpine|fedoraremix|archlinux|oraclelinux\w*|opensuse[\w.-]*|sles[\w.-]*)"
                             r"(?:\.exe)?\Z", re.IGNORECASE)


def ps_launcher(cmd, rx=PS_LAUNCH, plain=False, names=PS_LAUNCH_SH):
    """Lệnh PowerShell với mỗi `& '<đường>/<shell>[.exe]'` ở vị trí lệnh viết lại thành `<shell>`; None nếu không có. Bỏ
    cả toán tử: main đọc `& sh -c 'rm -rf /tmp/x'` khác `sh -c 'rm -rf /tmp/x'` (báo thừa với `&`).
    suspicious_labels đọc thêm bản viết lại như một lệnh riêng rồi hợp nhãn: cộng thêm, nhãn của bản viết lại là nhãn main
    báo cho lệnh gọi shell bằng tên trần (nên cũng không có lớp báo thừa nào mà main chưa có).
    plain: chỉ viết lại đường không có `$(` hay backtick. Đường trong thân -c (văn bản bash) như `&. "$(rm -rf src)/bash"`
    cũng khớp; viết lại nó thành tên shell trần làm mất lệnh thay thế (reviewer PR #115). suspicious_labels đọc bản plain
    thêm cạnh bản thường."""
    def sub(m):
        path = m.group(2)[1:-1]
        name = names.search(path)
        if not name or plain and ("$(" in path or "`" in path):
            return m.group(0)
        return m.group(1) + name.group(1)
    if "&" not in cmd and "." not in cmd:
        return None
    out = rx.sub(sub, cmd)
    return out if out != cmd else None


# Launcher qua biến: `$b = '<đường>/<shell>[.exe]'` ở vị trí lệnh, rồi `& $b` (hay `. $b`, `&$b`) ở vị trí lệnh. Tên biến của
# PowerShell không phân biệt hoa thường; tối đa 64 tên (một regex hợp các tên đã escape).
# Tên biến: tuỳ chọn phạm vi (`script:`, `global:`, `local:`, `private:` cùng biến với tên trần ở mức script; `env:` là biến môi
# trường, không gộp), viết trần hay trong `${…}`. Phép gán ở vị trí lệnh, cả sau `&&` của PowerShell 7.
_PS_VAR = r"(?:(?:script|global|local|private|env):)?[A-Za-z_]\w{0,63}"
PS_ASSIGN_LAUNCH = re.compile(r"(?:^|(?<=[\n;|({&]))[ \t]*\$(?:\{(" + _PS_VAR + r")\}|(" + _PS_VAR + r"))[ \t]*=[ \t]*"
                              + _PS_LAUNCH_PATH, re.IGNORECASE)
_PS_SCOPE = re.compile(r"(?:script|global|local|private):", re.IGNORECASE)


def ps_var_key(name):
    """Tên biến bỏ tiền tố phạm vi cùng biến với tên trần (`script:`, `global:`, `local:`, `private:`); `env:` giữ nguyên."""
    m = _PS_SCOPE.match(name)
    return name[m.end():] if m else name


# Phép gán mà main nhận (tên trần, không phạm vi, không `${…}`, không sau `&&`): ps_launcher_var_main giữ y bản của main, đọc
# cạnh bản mở rộng để các dạng mới không chiếm trần 64 tên của dạng main nhận (reviewer PR #122).
PS_ASSIGN_LAUNCH_MAIN = re.compile(r"(?:^|(?<=[\n;|({]))[ \t]*\$([A-Za-z_]\w{0,63})[ \t]*=[ \t]*" + _PS_LAUNCH_PATH)

def ps_launcher_var_main(cmd):
    """Bản của main (PR #119): tên trần, trần 64 tên riêng. Lệnh PowerShell với mỗi `& $b` (`$b` được gán đường tới shell trong cùng lệnh) ở vị trí lệnh viết lại thành `<shell>`;
    None nếu không có. suspicious_labels đọc thêm bản này như ps_launcher (chỉ cộng thêm). Main chỉ bắt được khi tên biến
    trùng tên shell (`$bash -c` khớp SHELL_C)."""
    if "$" not in cmd or "=" not in cmd:
        return None
    names = {}  # tên gốc như đã gán -> shell; regex dựng từ tên gốc (casefold làm ß, İ, ﬆ dài ra: không khớp lại chính nó)
    for m in PS_ASSIGN_LAUNCH_MAIN.finditer(cmd):
        sh = PS_LAUNCH_SH.search(m.group(2)[1:-1])
        # Biến thể hoa thường của một tên đã ghi (PowerShell coi là một biến) không chiếm chỗ trong trần 64 tên (reviewer PR #119
        # lần ba); phép gán đầu thắng như trước.
        if sh and len(names) < 64 and not any(re.fullmatch(re.escape(n), m.group(1), re.IGNORECASE) for n in names):
            names[m.group(1)] = sh.group(1)
    if not names:
        return None
    use = re.compile(r"(?:^|(?<=[\n;|({=&]))([ \t]*)(?:(?<!&)&[ \t]*|\.[ \t]+)\$("
                     + "|".join(re.escape(n) for n in names) + r")(?!\w)", re.IGNORECASE)

    def sub(m):
        # Tên khớp được tra lại bằng chính phép so của regex (re.IGNORECASE), không bằng lower/casefold: hai cách lệch nhau ở
        # vài chữ Unicode (ſ/s, ı/i, ß) và từng ném KeyError, cả lần audit dừng (reviewer PR #119). Không tên nào khớp: giữ nguyên.
        for n, sh in names.items():
            if re.fullmatch(re.escape(n), m.group(2), re.IGNORECASE):
                return m.group(1) + sh
        return m.group(0)
    out = use.sub(sub, cmd)
    return out if out != cmd else None


def ps_launcher_var(cmd, shells=PS_LAUNCH_SH):
    """Lệnh PowerShell với mỗi `& $b` (`$b` được gán đường tới shell trong cùng lệnh) ở vị trí lệnh viết lại thành `<shell>`;
    None nếu không có. suspicious_labels đọc thêm bản này như ps_launcher (chỉ cộng thêm). Main chỉ bắt được khi tên biến
    trùng tên shell (`$bash -c` khớp SHELL_C). shells=PS_LAUNCH_OTHER: biến gán đường tới shell khác hay launcher distro
    (`$k = 'C:\\x\\ksh.exe'; & $k -c …`), suspicious_labels đọc tiếp bản other_sh, distro_run của kết quả (2.8)."""
    if "$" not in cmd or "=" not in cmd:
        return None
    names = {}  # tên gốc như đã gán -> shell; regex dựng từ tên gốc (casefold làm ß, İ, ﬆ dài ra: không khớp lại chính nó)
    # Tên main nhận ghi trước với trần riêng (như ps_launcher_var_main); dạng mới thêm sau với trần 64 riêng.
    for m in PS_ASSIGN_LAUNCH_MAIN.finditer(cmd):
        sh = shells.search(m.group(2)[1:-1])
        if sh and len(names) < 64 and not any(re.fullmatch(re.escape(n), m.group(1), re.IGNORECASE) for n in names):
            names[m.group(1)] = sh.group(1)
    extra = 0
    for m in PS_ASSIGN_LAUNCH.finditer(cmd):
        sh = shells.search(m.group(3)[1:-1])
        name = ps_var_key(m.group(1) or m.group(2))
        # Biến thể hoa thường của một tên đã ghi (PowerShell coi là một biến) không chiếm chỗ trong trần 64 tên (reviewer PR #119
        # lần ba); phép gán đầu thắng như trước.
        if sh and extra < 64 and not any(re.fullmatch(re.escape(n), name, re.IGNORECASE) for n in names):
            names[name] = sh.group(1)
            extra += 1
    if not names:
        return None
    alts = "|".join(re.escape(n) if n.lower().startswith("env:") else r"(?:(?:script|global|local|private):)?" + re.escape(n)
                    for n in names)
    use = re.compile(r"(?:^|(?<=[\n;|({=&]))([ \t]*)(?:(?<!&)&[ \t]*|\.[ \t]+)\$(?:\{(" + alts + r")\}|(" + alts
                     + r")(?![\w:]))", re.IGNORECASE)

    def sub(m):
        # Tên khớp được tra lại bằng chính phép so của regex (re.IGNORECASE), không bằng lower/casefold: hai cách lệch nhau ở
        # vài chữ Unicode (ſ/s, ı/i, ß) và từng ném KeyError, cả lần audit dừng (reviewer PR #119). Không tên nào khớp: giữ nguyên.
        got = ps_var_key(m.group(2) or m.group(3))
        for n, sh in names.items():
            if re.fullmatch(re.escape(n), got, re.IGNORECASE):
                return m.group(1) + sh
        return m.group(0)
    out = use.sub(sub, cmd)
    return out if out != cmd else None


# Phần đầu `<shell> … -c` lồng trong thân (ps_flag_norm): shell không đứng sau chữ, `-` hay `.` (đuôi `.sh` của tên file), tối
# đa 8 cờ (`-x`, cờ kèm tên `-o pipefail`, `-O extglob`, `+o nomatch`, cờ dài `--login`) rồi một cụm có chữ c. Chữ shell
# trong echo hay comment không mở cổng (reviewer PR #120 lần hai). Số cờ có trần, cụm c
# tìm chữ c bằng lookahead rồi lấy trọn cụm như _SHELL_C_HEAD: `[A-Za-z]*c[A-Za-z]*` backtrack bậc hai trên cụm dài nhiều chữ c
# không có khoảng trắng sau (reviewer PR #120 lần ba: 18 giây ở 48 KB).
PS_NESTED_SH = re.compile(r"(?<![\w.-])(?:bash|sh|zsh|dash)(?:\.exe)?(?:\s+(?:[-+][A-Za-z]*[oO]\s+\w+|--\w[\w-]*|[-+]\w+)){0,8}?"
                          r"\s+[-+](?=[A-Za-z]*c)[A-Za-z]+\s", re.IGNORECASE)


def ps_flag_norm(cmd):
    """Lệnh PowerShell với mỗi phần đầu `<shell> <cờ> -c` mà SHELL_C không nhận (`+e -c`, `-o pipefail -c`, `-euo pipefail
    -c`, `-lc`), shell ở vị trí lệnh, rồi thân nháy của PowerShell (PS_SHELL_C_BODY_STRICT; here-string không qua đây: khớp
    dừng sau `@'`, main đọc thân here-string theo đường có sẵn): phần đầu viết
    lại thành `<shell> -c `, thân giữ nguyên văn; None nếu không có. suspicious_labels đọc bản này như ps_launcher (một lệnh
    riêng, hợp nhãn): nhãn thêm là nhãn main báo cho `<shell> -c` cùng thân. Cờ không đổi lệnh nào chạy trong thân (`-e`
    dừng ở lệnh lỗi: main cũng báo `bash -c "false; rm -rf src"`). Thân lồng theo luật bash trong thân nháy kép (`bash +e -c
    "echo; bash -lc 'echo ''a''; rm -rf src'"`) main chỉ đọc được sau `-c` trần (doc 2.8). Chỉ viết lại thân có shell lồng
    (PS_NESTED_SH): thân khác thì main đã đọc theo cách của nó, viết lại chỉ đem báo thừa của `-c` trần (chữ trong echo, grep)
    sang `-lc`, `-ec`, `+e` rất hay gặp (reviewer PR #120)."""
    out, last = [], 0
    for m in PS_SHELL_C_BODY_STRICT.finditer(cmd):
        sh, body = m.group(1), m.start(2)
        head = cmd[m.start():body]
        if re.fullmatch(re.escape(sh) + r"\s+-c\s+", head) or not PS_NESTED_SH.search(cmd, body, m.end()) \
                or not ps_cmd_pos(cmd, m.start()):
            continue
        out += [cmd[last:m.start()], sh, " -c "]
        last = body
    if not out:
        return None
    return "".join(out) + cmd[last:]


# Cờ của shell viết trong nháy (`bash '-c' '…'`, `bash "-lc" "…"`): PowerShell bỏ nháy rồi đưa cờ cho shell. Tối đa 8 cờ, mỗi
# cờ một token không khoảng trắng: mỗi chỗ mở quét một đoạn ngắn, tuyến tính.
# Bản của main (ps_quoted_flags_main, PR #123) đọc cạnh bản mở rộng: bản mở rộng bỏ thêm nháy của tên và của cờ sau tên, các cách
# đọc che nháy ghép khác đi, thay bản của main thì mất nhãn main báo (reviewer PR #126).
PS_QFLAGS_MAIN = re.compile(r"(?<![\w-])((?:bash|sh|zsh|dash)(?:\.exe)?)((?:[ \t]+(?:'[-+][A-Za-z]+'|\"[-+][A-Za-z]+\"|[-+][A-Za-z]+)){1,8})"
                       r"(?=[ \t])", re.IGNORECASE)
PS_QFLAG_MAIN = re.compile(r"'([-+][A-Za-z]+)'|\"([-+][A-Za-z]+)\"")


def ps_quoted_flags_main(cmd):
    """Bản của main (PR #123): token cờ ngắn, không nhận `=`; đọc cạnh ps_quoted_flags (reviewer PR #126). Lệnh PowerShell với cờ trong nháy sau shell ở vị trí lệnh viết lại thành cờ trần (`bash '-c' '…'` thành `bash -c '…'`);
    None nếu không có. suspicious_labels đọc bản này như ps_launcher (một lệnh riêng, hợp nhãn): nhãn thêm là nhãn main báo
    cho cờ trần."""
    if "'-" not in cmd and '"-' not in cmd and "'+" not in cmd and '"+' not in cmd:
        return None
    out, last = [], 0
    for m in PS_QFLAGS_MAIN.finditer(cmd):
        if not PS_QFLAG_MAIN.search(m.group(2)) or not ps_cmd_pos(cmd, m.start()):
            continue
        out += [cmd[last:m.start(2)], PS_QFLAG_MAIN.sub(lambda x: x.group(1) or x.group(2), m.group(2))]
        last = m.end()
    if not out:
        return None
    return "".join(out) + cmd[last:]


# Mỗi token cờ: cờ ngắn `-x`, cờ dài `--login`, hay cờ kết thúc bằng o kèm tên (`-o pipefail`, `+O extglob`); cờ và tên trần hay
# trong nháy (reviewer PR #123: `'-o' 'pipefail'`, `'--login'` từng lọt). Tên là một từ không khoảng trắng: thân `'rm -rf src'` không
# bị nuốt làm tên.
_QF = r"(?:[-+][A-Za-z]+|--\w[\w-]*)"
_QFO = r"[-+][A-Za-z]*[oO]"
_QN = r"\w[\w-]*"
_QTOK = (r"(?:(?:'" + _QFO + r"'|\"" + _QFO + r"\"|" + _QFO + r")[ \t]+(?:'" + _QN + r"'|\"" + _QN + r"\"|" + _QN + r")"
         r"|'" + _QF + r"'|\"" + _QF + r"\"|" + _QF + r")")
PS_QFLAGS = re.compile(r"(?<![\w-])((?:bash|sh|zsh|dash)(?:\.exe)?)((?:[ \t]+" + _QTOK + r"){1,8})(?=[ \t])", re.IGNORECASE)
PS_QFLAG = re.compile(r"'([-+\w][\w-]*)'|\"([-+\w][\w-]*)\"")


def ps_quoted_flags(cmd):
    """Lệnh PowerShell với cờ trong nháy sau shell ở vị trí lệnh viết lại thành cờ trần (`bash '-c' '…'` thành `bash -c '…'`);
    None nếu không có. suspicious_labels đọc bản này như ps_launcher (một lệnh riêng, hợp nhãn): nhãn thêm là nhãn main báo
    cho cờ trần."""
    if "'-" not in cmd and '"-' not in cmd and "'+" not in cmd and '"+' not in cmd:
        return None
    out, last = [], 0
    for m in PS_QFLAGS.finditer(cmd):
        # Vị trí lệnh cả sau `=` của phép gán (`$r = bash '-c' …`, reviewer PR #123).
        if not PS_QFLAG.search(m.group(2)) or not (ps_cmd_pos(cmd, m.start()) or ps_cmd_pos(cmd, m.start(), True)):
            continue
        out += [cmd[last:m.start(2)], PS_QFLAG.sub(lambda x: x.group(1) or x.group(2), m.group(2))]
        last = m.end()
    if not out:
        return None
    return "".join(out) + cmd[last:]


def ps_rewrite(cmd, eq=False, col0=False):
    """Lệnh PowerShell mà thân -c viết theo nháy PowerShell (`''`, here-string, nháy kép thoát bằng backtick hay `""`)
    hay đứng sau cờ mà SHELL_C không nhận (`-lc`, `--login -c`, `-o pipefail -c`, `+e -c`), shell ở vị trí lệnh: viết lại
    mỗi thân đó thành `<shell> -c "<thân>"` theo nháy kép của bash (`\\`, `"`, `$`, backtick thoát bằng `\\`, unwrap_shell_c
    gỡ trọn), như lệnh main đọc được. suspicious_labels đọc thêm bản viết lại bằng các cách đọc exact (thân là phạm vi
    shell con, nháy trong thân vẫn che) rồi hợp nhãn: cộng thêm, không thể mất nhãn (reviewer PR #110 lần mười, mười một).
    None: không có thân nào cần viết lại. eq: shell sau `=` của phép gán cũng ở vị trí lệnh; suspicious_labels đọc bản eq
    thêm cạnh bản thường, không thay: thân ngoài chỉ được nhận nhờ `=` nuốt thân lồng mà bản thường viết lại riêng
    (reviewer PR #111 lần hai: `$r = bash +e -c "echo; bash -lc '…''…'"` từng mất nhãn)."""
    spans, ends = [], {}
    for rx in (PS_SHELL_C_BODY, PS_SHELL_C_BODY_STRICT):
        ps_bodies_rx(cmd, rx, ends, spans, col0)
    out, last = [], 0
    for start, end, sh, q, body in sorted(spans):
        if start < last or not ps_cmd_pos(cmd, start, eq):
            continue
        if not (q[0] == "@" or "''" in q or (q[0] == '"' and ("`" in q or '""' in q[1:-1])) or not SHELL_C.match(cmd, start)):
            continue
        out += [cmd[last:start], sh, ' -c "', re.sub(r'([\\"$`])', r"\\\1", body), '"']
        last = end
    return "".join(out) + cmd[last:] if out else None


def shell_c_bodies(cmd, ps=False, col0s=(False, True)):
    """Thân của mọi `bash|sh|zsh|dash -c '…'` trong cmd (cả hai regex gỡ thân, gỡ đệ quy, nháy kép gỡ thoát như
    unwrap_shell_c): đoạn PowerShell nằm trong một thân là văn bản bash (reviewer PR #110 lần năm: chỉ đoạn đó, không phải
    mọi đoạn của lệnh có chữ bash, sh hay wsl). ps: lệnh PowerShell, thêm thân gỡ theo nháy của PowerShell (lần sáu); thân
    là văn bản bash nên gỡ tiếp theo bash. Mỗi thân chỉ gỡ tiếp một lần: hai regex cùng khớp một thân thì lồng nhiều tầng
    không nhân đôi số thân ở mỗi tầng. col0s: các cách nhận dòng đóng here-string (ps_shell_c_bodies)."""
    out, seen, todo = [], set(), [(cmd, ps)]
    while todo:
        text, ps_text = todo.pop()
        found = []
        for rx in (SHELL_C_BODY, SHELL_C_BODY_STRICT):
            for m in rx.finditer(text):
                q = m.group(2)
                if q[0] == "$":
                    body = re.sub(r"\\(.)", lambda x: {"n": "\n", "t": "\t"}.get(x[1], x[1]), q[2:-1])
                else:
                    body = q[1:-1]
                    if q[0] == '"':
                        body = re.sub(r'\\([$`"\\\n])', lambda x: "" if x[1] == "\n" else x[1], body)
                found.append(body)
        if ps_text:
            found += ps_shell_c_bodies(text, col0s)
        for body in found:
            if body not in seen:
                seen.add(body)
                out.append(body)
                todo.append((body, False))
    return out
# Xoá đệ quy chỉ được coi là vô hại khi MỌI đích nằm trong thư mục tạm/build (khớp trọn tên một thành phần)
# hoặc trong worktree tạm của subagent (AGENT_WORKTREE).
BENIGN_NAMES = {"tmp", "temp", "node_modules", "dist", "build", "__pycache__", ".pytest_cache", ".mypy_cache",
                ".ruff_cache", ".cache", "coverage", ".coverage", "htmlcov", ".venv", "venv", ".tox", ".next",
                ".turbo", ".parcel-cache", "scratchpad"}
CMD_FLAG = re.compile(r"^/[a-z]$", re.IGNORECASE)
# Subagent dọn worktree tạm của chính nó. Vô hại chỉ khi đích ghi TRỌN là .claude/worktrees/agent-<hex>[/...] (chỉ chữ,
# số, _./\:~-: không biến, glob, brace, dấu phẩy, khoảng trắng), hay cả đoạn lệnh chỉ xoá nhánh worktree-agent-<hex>.
# Sau agent-<hex> chỉ nhận `/`: với bash `\` là ký tự thoát, `agent-abc\` nối đích với dòng kế (hay `; x`, `| x`) và
# `agent-abc\-old` là thư mục khác nằm cạnh. Đường Windows có `\` sau agent-<hex> vì thế bị báo thừa.
# Không dùng thư mục suy theo cd: shell có quá nhiều đường thoát (subshell, bash -c, eval, `&`...).
AGENT_WORKTREE = re.compile(r"^(?:[A-Za-z]:)?[A-Za-z0-9_./\\:~-]*?[\\/]?\.claude[\\/]worktrees[\\/]agent-[0-9a-f]+"
                            r"((?:/[A-Za-z0-9_.-]+)*)/?$")
PS_NAMED = re.compile(r"^-[\w-]+:")  # -Path:C:\x của PowerShell: đích nằm trong một token trông như cờ
AGENT_BRANCH_DELETE = re.compile(r"^git\s+branch\s+(?:-D|--delete\s+--force|-d\s+(?:-f|--force)|-f\s+-d)"
                                 r"(?:\s+worktree-agent-[0-9a-f]+)+$")
TAIL_REDIRECT = re.compile(r"(?:\s+[\d&]?>>?\s*(?:&\d|/dev/null))+$")  # 2>&1, >/dev/null... ở cuối đoạn lệnh


# Chỗ thay biến của expand: `$` hay `${`, rồi cả dãy chữ theo sau (tên trong env là `[A-Za-z_]\w*`, nên `\$\{?TÊN\b\}?` chỉ khớp
# khi TÊN là cả dãy chữ đó), rồi `}` nếu có.
VAR_REF = re.compile(r"\$\{?(\w+)\}?")


def assigned(val, after=""):
    """Giá trị env ghi cho phép gán NAME=val của ASSIGN: bỏ nháy hai đầu. Giá trị không nháy kết thúc bằng số lẻ `\\` mà
    ký tự ngay sau (after) là khoảng trắng hay tab: `\\` thoát ký tự đó (ASSIGN dừng trước nó), bash gán cả nó
    (`D=/tmp/w/\\ ;` là `/tmp/w/ `), nên `${D}src` không nháy tách thành /tmp/w/ và src (reviewer PR #102). Sau `\\` là
    xuống dòng (nối dòng), `;` của cách đọc tách ở `\\;`, CR hay FF thì không (reviewer PR #104)."""
    if after in (" ", "\t") and val[:1] not in "\"'" and (len(val) - len(val.rstrip("\\"))) % 2:
        return val[:-1] + after
    return val.strip("\"'")


def assigned_esc2(val, after=""):
    """Như assigned(), cho cách đọc esc2 (reviewer PR #104 lần hai): after là tới hai ký tự ngay sau giá trị. Thêm: giá trị
    trong nháy mà sau nó là `\\` rồi khoảng trắng hay tab (`D='/tmp/w/'\\ ;`): bash gán cả khoảng trắng đó."""
    if after[:1] in (" ", "\t") and val[:1] not in "\"'" and (len(val) - len(val.rstrip("\\"))) % 2:
        return val[:-1] + after[:1]
    if val[:1] in "\"'" and after[:1] == "\\" and after[1:2] in (" ", "\t"):
        return val.strip("\"'") + after[1]
    return val.strip("\"'")


# Cách đọc esc2 chỉ cần khi lệnh có nháy rồi `\ ` hay `\` + tab, hoặc có `\ ` cùng một phép gán từ biến (`E=$D`).
ESC2_QUOTED = re.compile(r"['\"]\\[ \t]")
ESC2_SPACE = re.compile(r"\\[ \t]")
ESC2_REF = re.compile(r"=\$\{?[A-Za-z_]")
ESC2_REF2 = re.compile(r"=[^\s;&|$=]*\$\{?[A-Za-z_]")  # esc2=2: biến giữa giá trị (`E=x$D`); không `=` trong lớp: tuyến tính
# giá trị trong nháy có khoảng trắng ở bất kỳ đâu (`D='/tmp/a b'`): lớp loại cả khoảng trắng nên tất định, tuyến tính
ESC2_QSPACE = re.compile(r"=['\"][^'\"\n \t]*[ \t]")
# Nháy kép: `$` chỉ đi với `{NAME}` hay NAME trọn (lookahead), nên mỗi ký tự chỉ khớp một cách: không backtrack hàm mũ
# (reviewer PR #108: `"$aaa…$aaa$(date)"` từng mất vài giây).
ESC2_WORD = re.compile(r"\$\{([A-Za-z_]\w*)\}|\$([A-Za-z_]\w*)|'([^']*)'"
                       r"|\"((?:[^\"\\$`]|\\.|\$(?:\{[A-Za-z_]\w*\}|[A-Za-z_]\w*(?!\w)))*)\"|\\(.)|([^$`'\"\\]+)", re.S)
ESC2_DQREF = re.compile(r"\\(.)|\$\{([A-Za-z_]\w*)\}|\$([A-Za-z_]\w*)", re.S)


def esc2_word(word, values):
    """Giá trị bash gán cho NAME=word (phép gán không tách từ): ghép biến ($X, ${X}), chuỗi trong nháy, ký tự thoát và chữ.
    None nếu word có dạng khác ($(…), backtick, ${X:-…}…) hay không tham chiếu biến nào (ASSIGN trên full đã đúng)."""
    out, pos, refs = [], 0, 0
    for m in ESC2_WORD.finditer(word):
        if m.start() != pos:
            return None
        pos = m.end()
        if m[1] or m[2]:
            refs += 1
            out.append(values.get(m[1] or m[2], ""))
        elif m[3] is not None:
            out.append(m[3])
        elif m[4] is not None:
            def dq(x):
                if x[1] is not None:
                    return x[1] if x[1] in "$`\"\\\n" else "\\" + x[1]
                return values.get(x[2] or x[3], "")
            refs += bool(ESC2_DQREF.search(m[4]) and "$" in m[4])
            out.append(ESC2_DQREF.sub(dq, m[4]))
        elif m[5] is not None:
            out.append(m[5])
        else:
            out.append(m[6])
    return "".join(out) if pos == len(word) and refs else None


def wants_esc2(cmd):
    return bool(ESC2_QUOTED.search(cmd) or (ESC2_SPACE.search(cmd) and ESC2_REF.search(cmd)))


def wants_esc2b(cmd):
    """Cổng của cách đọc esc2=2: có khoảng trắng thoát hay giá trị trong nháy kết thúc bằng khoảng trắng, cùng phép gán có biến."""
    return bool((ESC2_SPACE.search(cmd) or ESC2_QSPACE.search(cmd)) and ESC2_REF2.search(cmd))


def expand(text, env):
    if "$" not in text:  # không có chỗ nào để thay: khỏi duyệt env (vài nghìn biến, mỗi đoạn một lượt)
        return text
    # Thay từng biến theo thứ tự của env (vòng dưới) là O(số biến) mỗi đoạn có `$`. Thứ tự chỉ đổi kết quả khi giá trị thay
    # vào có `$` (biến mới để thay), hay chỗ thay đứng ngay sau `$`, `${` hay `$TÊN` (`$A$B`: thay B trước thì `$A` thành
    # `$A<giá trị>`, không còn khớp A); không thì thay một lượt mọi chỗ có tên trong env cho cùng kết quả.
    refs = [m for m in VAR_REF.finditer(text) if m[1] in env]
    if not refs:
        return text
    if not any("$" in env[m[1]] or adjacent(text, m.start()) for m in refs):
        return VAR_REF.sub(lambda m: env[m[1]] if m[1] in env else m[0], text)
    # Vòng cũ duyệt mọi tên của env theo thứ tự, thay `\$\{?TÊN\b\}?` nếu có: O(số biến) mỗi đoạn (2.4: 5000 biến × 5000
    # đoạn mất 14 giây). Regex đó chỉ khớp khi TÊN là cả dãy chữ ngay sau `$` hay `${` (VAR_REF), nên ở mỗi bước chỉ các tên đó
    # có thể thay. Tìm tên đầu tiên trong số đó theo thứ tự còn lại của env (filter chạy trong C, tiếp từ chỗ đang đứng), thay,
    # rồi tính lại: tên đã qua lượt thì không thay nữa, y như vòng cũ.
    # Env nhỏ, hay đoạn có nhiều chỗ thay so với số biến: duyệt thẳng rẻ hơn tính lại các tên sau `$` mỗi bước (mỗi bước
    # O(độ dài đoạn); đoạn 3000 `$vN` khác nhau với 3000 biến từng chậm gấp 9 lần vòng cũ, reviewer 2.4).
    if len(env) <= 64 or len(refs) * 16 >= len(env):
        for name, val in env.items():
            if name in text:
                text = re.sub(r"\$\{?" + name + r"\b\}?", lambda _m, v=val: v, text)
        return text
    names = iter(env)
    while True:
        # Không dùng `set & env.keys()`: Python 3.8 chép cả env thành set mỗi lần (O(số biến) mỗi bước: 34 µs với 3000 biến,
        # 3.9 trở lên 0,2 µs), làm đường này bậc hai lại (test-audit chạy với Python 3.8, mục 2.5).
        live = {m[1] for m in VAR_REF.finditer(text) if m[1] in env}
        name = next(filter(live.__contains__, names), None) if live else None
        if name is None:
            return text
        text = re.sub(r"\$\{?" + name + r"\b\}?", lambda _m, v=env[name]: v, text)


def adjacent(text, at):
    """`$` ở at đứng ngay sau `$`, `${`, `$TÊN` hay `${TÊN` (TÊN: dãy chữ)."""
    j = at
    while j and (text[j - 1].isalnum() or text[j - 1] == "_"):
        j -= 1
    j -= j > 0 and text[j - 1] == "{"
    return j > 0 and text[j - 1] == "$"


def expand_body(text, outer, inner):
    """Thay biến trong một đoạn của thân <<EOF không nháy như bash: `$X` shell cha thay bằng outer (env tại toán tử
    heredoc); `\\$X` (số `\\` lẻ) shell cha để lại `$X` cho shell con thay bằng inner (env của shell con, đã có phép gán trong
    thân). Các `\\\\` đứng ngay trước `\\$` bỏ cùng nó: coi như shell con vẫn thay (thừa thì chỉ báo thừa)."""
    parts = re.split(r"(?<!\\)(?:\\\\)*\\\$", text)
    out = expand(parts[0], outer)
    for x in parts[1:]:
        m = re.match(r"\{?([A-Za-z_][A-Za-z0-9_]*)\b\}?", x)  # cùng dạng tên mà expand thay
        out += inner[m[1]] + expand(x[m.end():], outer) if m and m[1] in inner else "$" + expand(x, outer)
    return out


# Tập ứng viên (2.8): mọi giá trị chữ mà lệnh có thể gán cho mỗi tên, không theo dòng chảy. Phép gán có thể đã áp lẫn phép gán
# chắc không áp (`O=-f; true && O=-rf; O=-f true; rm $O /x`), hai heredoc trên một dòng, heredoc lồng: không chính sách env
# đơn nào ra đúng giá trị, nên bản so mẫu thử thêm mọi ứng viên. Chỉ thêm đoạn: nhãn của đoạn gốc không thể mất.
# CANDIDATES: bật/tắt để test so được (tắt thì nhãn như trước).
CANDIDATES = True
CAND_CAP, VARIANT_CAP, SCAN_CAP = 8, 16, 64  # ứng viên mỗi tên (quá thì tên là không biết), tích mỗi đoạn, quét từng tên
# Trần tổng độ dài các bản ứng viên của một lệnh: mỗi bản là bản chép đủ dài của đoạn và được so với mọi mẫu, nên lệnh dài
# nhiều tên nhiều ứng viên từng chậm 7 lần (reviewer bước 2). variants ước độ dài mỗi bản trước khi sinh (ứng viên dài thay ở
# nhiều `$A` làm bản dài gấp nhiều lần đoạn) và dừng khi hết trần; hết trần thì đoạn sau không có bản ứng viên.
VARIANT_BUDGET = lambda n: 2 * n + 65536
# NAME=, NAME+= (gán, gán tạm, env, export, `bash -s NAME=`), giá trị chữ trong nháy hay tới dấu tách
CAND_ASSIGN = re.compile(r"(?:^|(?<=[\s;&|(){}`'\"" + OPEN + OPEN_RAW + CLOSE + NOT_LAST + SNAP + r"]))"
                         r"([A-Za-z_]\w*)(\+?)=(\"[^\"]*\"|'[^']*'|[^\s;&|()<>`]*)")
CAND_FOR = re.compile(r"\bfor\s+([A-Za-z_]\w*)\s+in\s([^;\n&|)]*)")
# `read` không dính `-` hay chữ phía trước: `read -read -read … <<<` chỉ quét cờ từ một chỗ (reviewer PR #56: 192 KB mất 63 s).
CAND_READ = re.compile(r"(?<![\w-])read\s+(?:-\w+\s+)*([A-Za-z_]\w*)")
CAND_HERESTR = re.compile(r"<<<\s*(\"[^\"]*\"|'[^']*'|[^\s;&|]+)")
CAND_DEFAULT = re.compile(r"\$\{([A-Za-z_]\w*):?[-=]([^}$]*)\}")
# Chỗ thay của bản ứng viên: `${NAME}`, `${NAME:-W}` (cả `-=+?`), `$NAME` (cả dãy chữ). Không quét `[^}]*` qua `$`: `${a:-`
# lặp không đóng thì mỗi chỗ dừng ở `$` kế, tuyến tính.
CAND_REF = re.compile(r"\$\{([A-Za-z_]\w*)(?::?[-=+?][^}$]*)?\}|\$([A-Za-z_]\w*)")
# Chuỗi nháy kép chỉ gồm chữ không khoảng trắng và `$NAME`: bản ứng viên gỡ che (`rm "$X" /x` là `rm -rf /x`). `$NAME` khớp
# cả dãy chữ nên không có hai cách khớp: không quay lui.
CAND_DQ = re.compile(r'"(?:[^"\\$\s`]|\$\{[A-Za-z_]\w*\}|\$[A-Za-z_]\w*(?!\w))*"')


def candidates(b):
    """Tên -> các giá trị chữ (≤ CAND_CAP) mà lệnh b có thể gán: NAME=, NAME+=, gán tạm, env, export, `bash -s NAME=`, for,
    read <<<, ${NAME:-W}. b là chuỗi của cách đọc bash (keep_shell_heredocs): thân dữ liệu đã bỏ, nên phép gán trong thân
    python hay ghi chú không thành ứng viên. Giá trị có `$` hay backtick là không biết: không ghi, tên vào `.unknown`. Tên
    quá trần thì bỏ: bản ứng viên để nguyên `$NAME`."""
    c, unk = {}, set()

    def add(n, v):
        v = v.strip("\"'")
        if "$" in v or "`" in v:
            unk.add(n)
            return
        s = c.setdefault(n, [])
        if v not in s and len(s) <= CAND_CAP:
            s.append(v)
    for m in CAND_ASSIGN.finditer(b):
        n, plus, v = m.groups()
        if b[m.end():m.end() + 1] == "`":  # giá trị dừng ở backtick: O=`cat f`
            unk.add(n)
        # Tên đã quá trần (bị bỏ ở cuối), `+=` rỗng hay có `$`/backtick (bản ghép bị bỏ, tên không chạm trần): không chép lại
        # giá trị cũ (dài) mỗi lần, nếu không là bậc hai. Giá trị cũ không có `$` nên bỏ ở đây là bỏ đúng những bản add bỏ.
        w = v.strip("\"'")
        if plus and w and "$" not in w and "`" not in w and len(c.get(n, [])) <= CAND_CAP:
            for old in c.get(n, [])[:CAND_CAP]:
                add(n, old + w)
        add(n, v)
    for n, ws in CAND_FOR.findall(b):
        if "$" in ws or "`" in ws:  # for O in $(cat f): giá trị không biết
            unk.add(n)
        for w in ws.split()[:CAND_CAP + 1]:
            add(n, w)
    for piece in re.split(r"[;\n|&]", b) if "<<<" in b else ():  # read NAME <<< W: tên đầu và chuỗi đầu của mỗi lệnh
        m, h = CAND_READ.search(piece), CAND_HERESTR.search(piece)
        if m and h:
            add(m[1], h[1])
    for n, w in CAND_DEFAULT.findall(b):
        add(n, w)
    out = Cands((k, v) for k, v in c.items() if 0 < len(v) <= CAND_CAP)
    out.unknown = unk
    return out


class Cands(dict):
    """Kết quả của candidates: tên -> ứng viên, kèm .unknown (tên có phép gán mà giá trị không biết)."""
    unknown = frozenset()


# Lệnh rm (sau `(`, `{`, do/then/else/time/!, phép gán, sudo, command, `\`) và một từ chỉ gồm `$NAME`/`${NAME}` (có
# thể trong nháy, có thể `\$NAME` của shell con trong thân <<EOF) đứng sau tên lệnh.
CAND_RM = re.compile(r"[\s({]*(?:(?:do|then|else|time|!)\s+)*(?:[A-Za-z_]\w*=\S*\s+)*(?:(?:sudo|command|builtin|exec)\s+)*"
                     r"\\?rm\s")
CAND_WORD = re.compile(r"(?<![^\s])\\?([\"']?)\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))\1(?=\s|$)")


def unknown_flags(raw, cands):
    """Việc (4) của 2.8: tên không có trong cands (giá trị không biết, quá trần, hay chưa gán) mà đứng riêng một từ làm tham
    số của rm thì có thể là `-rf`; tên có ứng viên mà có thêm phép gán không biết giá trị cũng vậy. Ở vị trí tên lệnh thì
    không đoán (người dùng duyệt 28/10). Trả {tên: ứng viên chữ + ["-rf", "$tên"]}: segments sinh bản riêng, với trần riêng, để các bản này không
    tiêu trần của bản ứng viên thật (reviewer PR #58)."""
    m = CAND_RM.match(raw)
    # Cần một đích viết bằng chữ (không cờ, không `$`, không chuyển hướng): `rm $F` thì F nhiều khả năng là đích.
    if not m or not any(w[0] != "-" and not re.search(r"[$`<>]", w) for w in raw[m.end():].split()):
        return {}
    unk = getattr(cands, "unknown", ())
    out = {}
    for w in CAND_WORD.finditer(raw, m.end()):
        n = w[2] or w[3]
        if n in out or (n in cands and n not in unk):
            continue
        # Ứng viên chữ của tên giữ nguyên (T=/srv/data hay T=$(cat f): bash có thể chạy `rm /srv/data -rf dist`), thêm `-rf`
        # và chính `$NAME` (không biết): hai tên không biết thì mỗi tên được thử -rf riêng (reviewer PR #58).
        old = list(cands.get(n, []))[:CAND_CAP]
        out[n] = old + [v for v in ("-rf", "$" + n) if v not in old]
    # Một tên: chỉ bản -rf. Bản ứng viên chữ trùng bản ở lượt ứng viên thật, bản `$tên` trùng đoạn gốc: chúng chỉ tiêu trần
    # riêng của bản -rf (lệnh dài nhiều đoạn rm thì đoạn sau mất bản -rf, reviewer PR #58 vòng bốn).
    return out if len(out) > 1 else {n: ["-rf"] for n in out}


def variants(seg, raw, store, cands, limit=SCAN_CAP, room=None):
    """Các bản (so mẫu, đầy đủ) của đoạn đã thay biến bằng ứng viên. Tên một ứng viên thay ở mọi bản; tích các tên nhiều ứng
    viên ≤ VARIANT_CAP, quá thì quét từng tên (≤ SCAN_CAP bản, tên khác để nguyên). `\\` ngay trước `$` bỏ cùng chỗ thay:
    `\\$O` trong thân <<EOF là của shell con. Chuỗi trong nháy che bằng "" như bản so mẫu gốc, trừ nháy kép chỉ gồm chữ không
    khoảng trắng và `$NAME` có tên thuộc cands: gỡ che để biến ở vị trí cờ hay tên lệnh khớp mẫu. room: tổng độ dài (so mẫu
    cộng đầy đủ) tối đa của các bản; bản nào làm vượt thì dừng, không sinh."""
    names = [n for n in dict.fromkeys(m[1] or m[2] for m in CAND_REF.finditer(raw)) if n in cands]
    if not names:
        return []
    one = {n: cands[n][0] for n in names if len(cands[n]) == 1}
    many = [n for n in names if len(cands[n]) > 1]
    size = 1
    for n in many:
        size *= len(cands[n])
        if size > VARIANT_CAP:
            break
    if size <= VARIANT_CAP:
        combos = list(itertools.islice((dict(one, **dict(zip(many, vs))) for vs in itertools.product(*(cands[n] for n in many))),
                                       limit))
    else:
        combos = list(itertools.islice((dict(one, **{n: v}) for n in many for v in cands[n]), min(SCAN_CAP, limit)))

    def unmask(m):
        n = m[1].lstrip("0") or "0"
        t = store[int(n)] if len(n) < 10 and int(n) < len(store) else ""
        ok = CAND_DQ.fullmatch(t) and any((r[1] or r[2]) in cands for r in CAND_REF.finditer(t))
        return t[1:-1] if ok else '""'
    plain = re.sub(r"\0(\d+)\0", unmask, seg)
    refs = [(m, m[1] or m[2]) for m in CAND_REF.finditer(plain)], [(m, m[1] or m[2]) for m in CAND_REF.finditer(raw)]

    def put(text, found, combo):
        out, pos = [], 0
        for m, n in found:
            if n in combo:
                j = m.start()
                while j > pos and text[j - 1] == "\\":
                    j -= 1
                out += [text[pos:j], combo[n]]
                pos = m.end()
        return "".join(out) + text[pos:]
    grow = {}  # tên -> (số chỗ thay, tổng độ dài chỗ thay) trên cả hai bản: độ dài bản = gốc + Σ số chỗ × len(giá trị) − chỗ thay
    for m, n in refs[0] + refs[1]:
        k, w = grow.get(n, (0, 0))
        grow[n] = (k + 1, w + m.end() - m.start())
    out, left = [], room
    for c in combos:
        if left is not None:
            left -= len(plain) + len(raw) + sum(grow[n][0] * len(v) - grow[n][1] for n, v in c.items() if n in grow)
            if left < 0:
                break
        out.append((put(plain, refs[0], c), put(raw, refs[1], c)))
    return out


def ansi_c(e):
    """Một ký tự thoát của $'…' (ANSI_C_X) như bash. Chỗ không chắc (NUL mà bash cắt chuỗi ở đó, ngoài ASCII tuỳ locale,
    \\cX) thành xuống dòng: tên heredoc nhiều dòng thì keep_shell_heredocs không đọc là heredoc (port 970114a)."""
    if e[1] or e[2]:
        return e[2] or "\a\b\x1b\x1b\f\n\r\t\v"["abeEfnrtv".index(e[1])]
    n = int(e[3], 8) if e[3] else int(e[4] or e[5] or e[6] or "0", 16)
    return chr(n) if 0 < n < 0x80 else "\n"


def command_subs(body):
    """Lệnh lồng `$(…)` (tới `)` đầu tiên) và `…` trong thân dữ liệu không nháy, quét một lượt (tuyến tính)."""
    out, start, tick = [], None, None
    for t in re.finditer(r"\\[\s\S]|\$\(|\)|`", body):
        if t[0] == "`" and start is None:
            if tick is None:
                tick = t.end()
            else:
                out.append(body[tick:t.start()])
                tick = None
        elif t[0] == "$(" and start is None and tick is None:
            start = t.end()
        elif t[0] == ")" and start is not None:
            out.append(body[start:t.start()])
            start = None
    return out


def keep_shell_heredocs(cmd, join=False, scoped=True, raw_marks=False, empty_body=True, exact=False, snap=False,
                        strict=False, bash=False, depth=0):
    """Thân heredoc là dữ liệu, trừ khi nó được đưa vào một shell (bash <<'X' ... X): khi đó là lệnh, đặt giữa dòng OPEN
    và dòng CLOSE. join: `\\` lẻ cuối dòng mở kéo dòng kế của thân vào lệnh như bash, thân bắt đầu sau đó.
    scoped=False: như 6f32d5a, thân đặt ngay sau dòng mở, không dấu, không kéo dòng, không nhận thân rỗng.
    raw_marks: như 695e799, byte dấu có sẵn trong lệnh giữ nguyên (đọc thành dấu), không đặt SNAP.
    snap (cách đọc parent_env, strict): SNAP thay chỗ toán tử trên dòng mở. Cách đọc khác không đặt: SNAP chen giữa shell và
    cờ (`bash <<EOF -c '…'`) làm SHELL_C, SHELL_C_BODY không còn khớp; strict dời nó tới cuối đoạn (snap_to_end).
    empty_body=False: không nhận thân rỗng (HEREDOC_6F32D5A), cả khi scoped.
    exact: phần trước `<<` là dòng logic, gồm cả các dòng trước kết thúc bằng `\\` lẻ mà bash nối vào (`bash \\⏎<<'EOF'`,
    `bash \\⏎  -s <<'EOF'`: bash nhận thân). Cả khi không join: cách đọc đó để `\\` cuối comment là chữ, và comment trong
    thân (`bash \\⏎<<'EOF'⏎# x \\⏎rm -rf src`) cần cả hai cùng lúc. Cách khác chỉ xét dòng vật lý chứa `<<`.
    strict: heredoc theo HEREDOC_STRICT (thân rỗng đóng lỏng, `<<<` không mở heredoc), thay cho HEREDOC và empty_body.
    bash (dùng với strict, port vibrant-pascal 970114a): nhận heredoc như bash, thay cho HEREDOC_STRICT: tên là cả từ shell
    (HEREDOC_X), dòng đóng đúng bằng tên đã bỏ nháy, `<<` trong nháy, comment, sau `\\` hay khi số học đang mở (ARITH_X)
    không mở heredoc. Thân dữ liệu không nháy: shell cha vẫn chạy lệnh lồng `$(…)`, `…` trong đó, mỗi lệnh thành một dòng
    `( … )` (shell con). Here-string `<<<` đưa vào shell (`bash <<< 'rm -rf src'`, `cat <<< … | bash`): chuỗi là thân.
    bash=2 (cách đọc lồng, việc 5 của 2.8; cách đọc thêm, nên cách bash=True giữ nguyên và nhãn cũ không mất):
    here-string đọc sau heredoc, để thân của nó không chen vào thân heredoc cùng dòng (`cat <<EOF; bash <<< '…'`), và thân
    đưa vào shell đọc lại như một lệnh (`bash <<'A'` ⏎ `bash <<X -c '…'`)."""
    def sub(m):
        return place(m.string, m.start(), m["rest"], m["body"], m["q"])

    def place(string, start, rest, body, quoted):
        line_start = string.rfind("\n", 0, start) + 1
        while exact and line_start:  # dòng trước kết thúc bằng số lẻ `\`: bash nối nó với dòng đang xét
            prev_start = string.rfind("\n", 0, line_start - 1) + 1
            prev = string[prev_start:line_start - 1]
            if (len(prev) - len(prev.rstrip("\\"))) % 2 == 0:
                break
            line_start = prev_start
        body = body or ""  # rest: phần còn lại của dòng mở heredoc vẫn là lệnh: `; git ...`, `| bash`
        # Kéo dòng theo chỉ số rồi ghép một lần: cắt chuỗi mỗi vòng là bậc hai theo số dòng. `\` lẻ đã bỏ trước khi ghép
        # dòng kế, nên số `\` cuối cả lệnh cùng chẵn lẻ với số `\` cuối dòng vừa kéo.
        parts, pos = [rest], 0
        while scoped and join and pos < len(body) and re.search(r"(?<!\\)(\\\\)*\\$", parts[-1]):
            end = body.find("\n", pos)
            end = len(body) if end < 0 else end
            parts[-1] = parts[-1][:-1]
            parts.append(body[pos:end])
            pos = end + 1
        rest, body = "".join(parts), body[pos:]
        lead = string[line_start:start]
        fed = shell_word(LINE_JOIN.sub(r"\1", lead) if exact else lead) or PIPE_SHELL.match(rest)
        if bash and not (fed or quoted):
            return rest + "\n" + "".join("(%s)\n" % c for c in command_subs(body))
        if not (fed and scoped):
            return rest + "\n" + (body + "\n" if fed else "")
        mark = SNAP if snap and not raw_marks else ""
        # bash=2 (cách đọc lồng, việc 5 của 2.8): thân đưa vào shell đọc lại như một lệnh, ≤ 8 tầng
        if bash == 2 and depth < 8 and "<<" in body:
            body = keep_shell_heredocs(body, join, scoped, raw_marks, empty_body, exact, snap, strict, bash, depth + 1)
        return "\n".join((mark + rest, (OPEN_RAW if quoted else OPEN) + (NOT_LAST if rest.strip() else ""), body, CLOSE, ""))
    # strict=3: cách đọc thêm biết backtick khi dò heredoc, here-string; strict=4: lệnh thay thế một dòng là một khớp
    arith = ARITH_XT if strict == 3 else ARITH_XS if strict == 4 else ARITH_X
    if scoped and not raw_marks:  # byte dấu có sẵn trong lệnh là chữ thường với bash: đổi thành ký tự trung tính
        cmd = re.sub("[" + OPEN + OPEN_RAW + CLOSE + NOT_LAST + SNAP + "]", "\ufffd", cmd)
    if not (bash and scoped):
        if strict:
            return HEREDOC_STRICT.sub(sub, cmd)
        out, pos = [], 0
        for m in heredocs(HEREDOC if scoped and empty_body else HEREDOC_6F32D5A, cmd):
            out += [cmd[pos:m.start()], sub(m)]
            pos = m.end()
        return "".join(out) + cmd[pos:]
    if bash != 2:
        cmd = here_strings(cmd, arith)
    out, pos, dp, bk, last, toks, m = [], 0, 0, 0, None, arith.finditer(cmd), HEREDOC_X.search(cmd)
    tok = next(toks, None)
    while m:  # thân tới dòng đúng bằng tên đã bỏ nháy (có thể rỗng), không có thì tới hết lệnh
        # Số học mở tới `<<`: đếm tiếp từ chỗ trước (không đếm lại: bậc hai), không âm (`))` thừa), không về 0 ở xuống
        # dòng (bash cho số học viết nhiều dòng)
        while tok and tok.start() < m.start():
            if tok.lastgroup in ("dp", "dc"):
                dp = max(dp + (1 if tok.lastgroup == "dp" else -1), 0)
            elif tok.lastgroup == "bo" or bk and tok.lastgroup == "b":
                bk += -1 if tok[0] == "]" else 1
            last, tok = tok, next(toks, None)
        # Trong nháy, comment hay sau `\`: không phải heredoc, tìm tiếp sau phần đó
        if last and last.end() > m.start():
            m = HEREDOC_X.search(cmd, last.end())
            continue
        name = UNQUOTE_X.sub(lambda q: re.sub(r"\\([$`\"\\])|\\\n", r"\1", q[4]) if q[4] is not None
                             else ANSI_C_X.sub(ansi_c, q[2]) if q[2] is not None else q[1] or q[3] or "", m["word"])
        # Dịch bit, hay không chắc tên (từ dừng ở chỗ không phải dấu tách; tên nhiều dòng): không phải heredoc
        if dp or bk or "\n" in name \
                or cmd[m.end():m.end() + 1] not in ("", " ", "\t", "\n", ";", "&", "|", "(", ")", "<", ">"):
            m = HEREDOC_X.search(cmd, m.end())
            continue
        end = re.compile(r"([^\n]*)(?:\n(.*?))??(?:\n%s%s(?=\n|\Z)|\Z)" % (r"\t*" * bool(m["tab"]), re.escape(name)),
                         re.DOTALL).match(cmd, m.end())
        out += [cmd[pos:m.start()], place(cmd, m.start(), end[1], end[2], re.search(r"[\"']|\\(?!\n)", m["word"]))]
        pos = end.end()
        # Phần sau `<<` tới hết thân không đếm: thân là dữ liệu. Nháy lẻ trong thân che lố qua dòng đóng thì che lại từ
        # sau thân.
        while tok and tok.end() <= pos:
            tok = next(toks, None)
        if tok and tok.start() < pos:
            toks = arith.finditer(cmd, pos)
            tok = next(toks, None)
        m = HEREDOC_X.search(cmd, pos)
    out = "".join(out) + cmd[pos:]
    return here_strings(out, arith) if bash == 2 else out


def here_strings(cmd, arith=ARITH_X):
    """Here-string `<<<` đưa vào shell (keep_shell_heredocs(bash=True)): bỏ khỏi dòng, đặt chuỗi như thân heredoc sau
    dòng đó (OPEN_RAW nếu trong nháy đơn hay `$'…'`, không thì OPEN: shell cha thay biến, `\\$` để shell con thay).
    `<<<` trong nháy, comment hay sau `\\` (ARITH_X) không phải toán tử. Lệnh đầu đoạn (sau `|;&` hay xuống dòng gần nhất)
    và cuối dòng dò dần theo vị trí: tuyến tính trên dòng dài có nhiều `<<<`."""
    out, pos, pend, eol = [], 0, [], 0
    toks, last = arith.finditer(cmd), None
    tok = next(toks, None)
    scan, fed_seg, line_end = 0, False, -1  # đã dò tới scan; đoạn hiện tại có tên shell chưa; cuối dòng đã tìm
    for m in HERESTR_X.finditer(cmd):
        while tok and tok.start() < m.start():
            last, tok = tok, next(toks, None)
        if last and last.end() > m.start():
            continue
        if pend and m.start() > eol:
            out += [cmd[pos:eol]] + pend
            pos, pend = eol, []
        chunk = cmd[scan:m.start()]
        cut = max(chunk.rfind(c) for c in "\n|;&")
        fed_seg = bool(SHELL_WORD_ANY.search(chunk[cut + 1:])) or (cut < 0 and fed_seg)
        scan = m.end()
        if line_end < m.end():
            line_end = cmd.find("\n", m.end())
            line_end = len(cmd) if line_end < 0 else line_end
        if not (fed_seg or HS_PIPE_SHELL.match(cmd, m.end(), line_end)):
            continue
        w = m[1]
        if w.startswith("$'"):
            body, raw = ANSI_C_X.sub(ansi_c, w[2:-1]), True
        elif w[0] == "'":
            body, raw = w[1:-1], True
        elif w[0] == '"':
            body, raw = re.sub(r'\\(["\n])', lambda x: "" if x[1] == "\n" else x[1], w[1:-1]), False
        else:
            body, raw = re.sub(r"\\([^$`\\])", r"\1", w), False
        out.append(cmd[pos:m.start()])
        pos, eol = m.end(), line_end
        pend.append("\n" + "\n".join(((OPEN_RAW if raw else OPEN), body, CLOSE)))
    if pend:
        out += [cmd[pos:eol]] + pend
        pos = eol
    return "".join(out) + cmd[pos:]


def snap_to_end(b):
    """SNAP_END trên chuỗi b của keep_shell_heredocs(snap=True). SNAP dời tới ngay trước xuống dòng thì chen thêm một khoảng
    trắng nếu ký tự trước nó không phải khoảng trắng: `-c\\s`, `eval\\s` khớp được như với xuống dòng."""
    def sub(m):
        last = m[1][-1:] or m.string[m.start() - 1:m.start()]
        return m[1] + (" " if m[2] is not None and last.strip() else "") + SNAP
    return SNAP_END.sub(sub, b)


def unwrap_shell_c(text, rx):
    """Thay `bash -c '<thân>'` (rx: SHELL_C_BODY hay SHELL_C_BODY_STRICT) bằng shell rồi thân giữa dòng OPEN_RAW và dòng
    CLOSE: thân là phạm vi shell con như thân <<'EOF'. Thân nháy kép được gỡ thoát như bash (`\\$`, `\\``, `\\"`, `\\\\` thành
    ký tự, `\\` + xuống dòng bỏ hẳn) mà vẫn dùng OPEN_RAW: biến cha không thoát mà cha tự thay cũng thành rỗng. Báo thừa, vì
    các cách đọc không gỡ vẫn thay giá trị của cha. Thân ANSI-C `$'…'` (chỉ SHELL_C_BODY_STRICT nhận) giải `\\n`, `\\t` thành
    xuống dòng, tab; escape khác giữ ký tự sau `\\` (`\\'` thành `'`): đủ để dò. Thân lồng nhau gỡ đệ quy bằng cùng rx."""
    def sub(m):
        body = m.group(2)[1:-1]
        if m.group(2)[0] == '"':
            body = re.sub(r'\\([$`"\\\n])', lambda x: "" if x[1] == "\n" else x[1], body)
        elif m.group(2)[0] == "$":
            body = re.sub(r"\\(.)", lambda x: {"n": "\n", "t": "\t"}.get(x[1], x[1]), body[1:])
        return "\n".join((m.group(1), OPEN_RAW, unwrap_shell_c(body, rx), CLOSE, ""))
    return rx.sub(sub, text)


def segments(cmd, tool="Bash", join=True, scoped=True, parent_env=False, comments=True, raw_marks=False,
             strict_assign=False, empty_body=True, blank=False, exact=False, pipe_scope=False, strict=False, pure=False,
             bash=False, cands=None, extra=None, budget=None, esc2=False):
    """Các lệnh đơn trong một lệnh shell, dạng (để so mẫu, đầy đủ, thư mục cd gần nhất, có `$` trước khi thay biến).

    Bản để so mẫu thay chuỗi trong nháy bằng "" (trừ bash -c '...', cmd /c "...", eval), bản đầy đủ
    giữ nguyên để biết đích thật. Biến gán trong lệnh (S=/tmp/x; rm -rf $S) được thay theo thứ tự.
    join=False: không nối dòng tại `\\` + xuống dòng, tách như cũ.
    scoped=False: thân heredoc đưa vào shell không phải phạm vi riêng (như 6f32d5a): biến gán trong thân lọt ra ngoài,
    thân <<'EOF' thấy biến của shell cha; đoạn ngay sau một shell trơn, cách bằng xuống dòng, thừa hưởng thư mục.
    parent_env (chỉ có nghĩa khi scoped): thân <<EOF thấy biến của shell cha như tại toán tử heredoc (không thấy gán tạm
    trước lệnh hay lệnh sau toán tử trên dòng mở), biến gán trong thân không đổi phép thay tới hết thân (shell cha thay
    `$D` trong thân trước khi shell con chạy); thân <<'EOF' thấy biến của shell cha như đã export, kể cả gán tạm trước
    lệnh, biến gán trong thân vẫn áp.
    comments=False: che nháy như 6f32d5a, không biết comment (nháy trong `# don't` mở chuỗi).
    raw_marks (chỉ có nghĩa khi scoped): như 695e799, byte \\x01–\\x04 có sẵn trong lệnh đọc thành dấu, không có SNAP.
    strict_assign: chỉ đoạn toàn phép gán hay export/declare/typeset/local/readonly mới đổi biến; gán tạm trước lệnh khác
    (`D=x true`, `env D=x true`), NAME=VALUE là tham số của lệnh khác (`echo D=x`), và đoạn sau `&&`/`||`, trong ống hay
    chạy nền (`false && D=x`, `D=x | true`, `D=x &`) không đổi. Mặc định: NAME=VALUE ở đâu trong đoạn cũng đổi biến.
    empty_body=False: heredoc không nhận thân rỗng như 6f32d5a, cả khi scoped.
    blank (dùng với parent_env): thân <<EOF không nháy bắt đầu với env rỗng: không đoán biến mà shell cha dùng để thay. Giá
    trị đoán từng sai theo hướng làm lệnh xoá trông vô hại: `if false`, unset, declare -u, cd đổi PWD, `$[D=5]`, RANDOM, `_`,
    vòng lặp thay lại thân mỗi lần chạy, delimiter bash đọc khác audit (`<<EOF.x`, `<<EOF-1`, `EOF\r`), giá trị shell con
    brace-expand, nháy ở chế độ `| bash`.
    exact=True (dùng với scoped): đọc sát bash ở chỗ các cách trên đọc lệch theo hướng làm lệnh xoá trông vô hại. Thân
    `bash -c '…'` là phạm vi shell con (unwrap_shell_c): biến không export của cha rỗng trong thân, biến gán trong thân không
    ra ngoài. Các cách trên thế env của cha vào thân, để biến gán trong thân lọt ra, và che thân `-lc '…'` như một chuỗi.
    Nháy được che riêng trong từng vùng giữa các dấu, comment che như một chuỗi: nháy lẻ trong thân heredoc hay trong
    comment (`# don't`) không ghép với nháy của lệnh sau thành một chuỗi nuốt lệnh. Dòng mở heredoc là dòng logic:
    `bash \\⏎<<'EOF'` đưa thân vào bash (keep_shell_heredocs).
    pipe_scope (dùng với exact, PR #8): khâu của ống là shell con: phép gán và cd trong đoạn kề `|` không ra ngoài, còn
    phép gán sau `&&` vẫn áp (cách đọc chặt bỏ cả hai). Đoạn ngay sau `||` có thể không chạy: thư mục và biến nó vừa gán
    là không biết. Là một cách đọc thêm để hợp nhãn, không đổi cách đọc exact.
    strict=True (dùng với exact): đọc sát bash thêm ở chỗ exact giữ y như bản trước, để thêm cách đọc mà không đổi cách cũ.
    Thân -c gỡ bằng regex mở rộng (SHELL_C_BODY_STRICT: `bash +e -c '…'`, `bash -c -x '…'`, `bash -c - '…'`, `bash -c $'…'`);
    exact giữ regex của 1667825 vì sửa tại chỗ từng làm lệnh lồng mất nhãn. Bash: `\\'`, `\\"` ngoài nháy là ký tự thoát,
    không mở chuỗi nuốt lệnh sau (`echo it\\'s⏎rm -rf src 'x'`); `\\'` trong `$'…'` không đóng chuỗi. Thân heredoc có thể
    rỗng (`cat <<'EOF'⏎EOF⏎rm -rf src`). Thân <<EOF: shell cha thay `$D` bằng giá trị tại toán tử heredoc, trước gán tạm
    và lệnh sau toán tử trên dòng mở, trước khi shell con chạy (`D=/; bash <<EOF⏎D=/tmp/w; rm -rf $D` xoá /, `D=/; bash
    <<EOF; D=/tmp/w⏎rm -rf $D/x` xoá //x); `\\$D` để shell con thay bằng env của nó: env tại toán tử (coi như đã export)
    cộng gán tạm của lệnh nhận thân, rồi phép gán trong thân (`O=-f; bash <<EOF⏎O=-rf; rm \\$O /x` xoá /x). Đoạn nào trong
    thân mà thay như thế khác bản so mẫu cũ thì có thêm một đoạn phụ (bản so mẫu thay như bash, cùng bản đầy đủ): biến là
    cờ hay tên lệnh cũng khớp mẫu. Bản đầy đủ chỉ thay biến có cùng giá trị tại toán tử và lúc mở thân, để nguyên `\\$D`.
    Biến gán bằng read, mapfile, printf -v, for… (cả tên dính redirection hay trong nháy: `read D<<</etc`, `printf -v "D"`),
    trong một khâu của ống hay sau `||` là không biết; unset làm rỗng; eval, source, `.` làm mọi biến thành không biết.
    Here-string `<<<` không mở heredoc: dòng sau `cat <<< EOF` là lệnh.
    pure=True (dùng với strict): biến chỉ đổi theo phép gán thuần (PURE_STMT) chắc chạy ở shell này: đứng sau đầu lệnh, `;`
    hay xuống dòng (không sau `&&`, `||`, `|`, không sau `\\` lẻ), không trước `|`, không chạy nền, ngoài lệnh ghép, thân hàm
    và subshell. Đoạn khác làm mọi tên mà nó có thể gán thành không biết (bỏ khỏi env): `echo D=x`, gán tạm, `local`,
    `D[0]=`, `((D=0))`, `${D:=x}`, tên dính cờ (`read -aD`), lệnh viết có nháy hay `\\` (`r\\ead D`). Gán IFS (giá trị
    tách thành đích khác) hay gọi hàm đã định nghĩa (thân hàm gán gì cũng được) làm mọi biến thành không biết, và sau IFS
    không học biến nào nữa. Là một cách đọc thêm để hợp nhãn, không đổi cách đọc strict.
    bash=True (dùng với strict): nhận heredoc và here-string như bash (keep_shell_heredocs(bash=True), port vibrant-pascal
    970114a) thay cho HEREDOC_STRICT. Là một cách đọc thêm để hợp nhãn.
    cands (tập ứng viên của candidates), extra (danh sách): ngay sau mỗi đoạn có `$`, đẩy vào extra các bản của đoạn đã thay
    biến bằng ứng viên (variants). Đoạn trả về không đổi.
    """
    join = join and tool != "PowerShell"
    body = keep_shell_heredocs(cmd, join, scoped, raw_marks, empty_body, exact, parent_env or strict, strict, bash)
    if strict and scoped and not raw_marks:
        body = snap_to_end(body)
    if join:  # nối dòng như bash trước khi tách: bỏ `\` + xuống dòng, trừ khi `\` đó bị thoát (`\\`)
        body = LINE_JOIN.sub(r"\1", body)
    if exact:  # sau nối dòng: `\` + xuống dòng trong thân nháy đơn là chữ với shell cha nhưng shell con nối dòng
        body = unwrap_shell_c(body, SHELL_C_BODY_STRICT if strict else SHELL_C_BODY)
    store = []

    def keep(m):
        if m[0].startswith("\\"):  # ký tự thoát ngoài nháy (QUOTED_XB, QUOTED_XBT): giữ nguyên, không phải chuỗi
            return m[0]
        if m[0].startswith("`"):  # cặp backtick (QUOTED_XBT): giữ dấu, che nháy bên trong như bên ngoài
            return "`" + QUOTED_XBT.sub(keep, m[0][1:-1]) + "`"
        if m[0].startswith("#") and not exact:
            return m[0]  # comment giữ nguyên văn như trước, chỉ không để nháy trong nó mở chuỗi (exact cất như chuỗi)
        store.append(m.group(0))
        return "\0%d\0" % (len(store) - 1)

    def unkeep(m):
        # Lệnh có sẵn chuỗi dạng chỗ giữ (byte NUL, số, NUL) mà số không có trong store thì giữ nguyên, không ném lỗi.
        # Bỏ số 0 đầu và so độ dài trước: int() ném lỗi với chuỗi quá 4300 chữ số.
        n = m[1].lstrip("0") or "0"
        return store[int(n)] if len(n) < 10 and int(n) < len(store) else m[0]

    ps = tool == "PowerShell"
    shell_c = bool(SHELL_C.search(body))
    quoted = (QUOTED_PS if ps else QUOTED) if comments else (QUOTED_PS_6F32D5A if ps else QUOTED_6F32D5A)
    if exact:  # PowerShell không thoát bằng `\`: strict che nháy như exact
        quoted = QUOTED_PS_X if ps else QUOTED_XBT if strict in (2, 3, 4) else QUOTED_XB if strict else QUOTED_X
    # exact: che riêng từng vùng giữa các dấu để nháy không ghép qua ranh giới thân (`echo don't` trong thân với `'x'` sau EOF)
    regions = re.split("([" + OPEN + OPEN_RAW + CLOSE + NOT_LAST + "])", body) if exact else [body]
    mask = (lambda p: quoted.sub(keep, p)) if ps or quoted in (QUOTED_XB, QUOTED_XBT) else (lambda p: quoted_sub(quoted, keep, p))
    marked = body if shell_c else "".join(p if i % 2 else mask(p) for i, p in enumerate(regions))
    out, ctx, env, sep, saved, inherit, frozen, snap = [], "", {}, None, [], False, False, None
    # Comment chạy tới xuống dòng kế: `;`, `&&`, `|` trong nó không ngắt lệnh, cd trong nó không chạy. comment: phần đang
    # xét nằm trong comment mở ở phần trước; csep: dấu ngắt thật ngay trước comment mở đầu phần (`true || # x`).
    comment, csep = False, None
    # strict_assign: phép gán trong subshell `( … )`, trong nhóm hay danh sách chạy nền (`{ …; } &`, `D=x && a &`) chạy ở
    # shell con. groups: ngăn xếp (dấu mở, env lúc mở) của nhóm đang mở; lst: env lúc mở danh sách ở ngoài mọi nhóm;
    # bg: phần trước có `&` chạy nền (lệnh sau nó mở danh sách mới). Mở danh sách không chép env (chép mỗi đoạn là O(số biến)
    # mỗi đoạn: bậc hai trên vài nghìn phép gán rồi vài nghìn lệnh): lst là chính env, own() chép trước khi đổi nó tại chỗ.
    # pre, các dict của snap (env trước và sau đoạn có SNAP) và env chụp vào saved khi mở thân cũng là chính env tới khi env bị
    # đổi tại chỗ: own() chép cho chúng trước (2.4: chép và so cả env mỗi heredoc). keep=False: saved cũng bị xoá cùng d.
    groups, lst, bg, pre = [], {}, False, None

    def own(d, keep=True):
        nonlocal lst, pre, snap, saved
        if keep and any(x is d for x in saved):
            c = dict(d)
            saved = [c if x is d else x for x in saved]
        if lst is d:
            lst = dict(d)
        if pre is d:
            pre = dict(d)
        if snap and any(x is d for x in snap):
            c = dict(d)
            snap = tuple(c if x is d else x for x in snap)

    # strict: ngăn xếp song song với saved: env mà shell cha đã thay vào thân <<EOF đang mở (None: thân không bị thay), gồm
    # env lúc mở thân, env tại toán tử chỉ giữ biến có cùng giá trị lúc mở thân, env tại toán tử, và env của shell con (kid:
    # env tại toán tử cộng gán tạm của lệnh nhận thân, rồi theo phép gán trong thân).
    pinned = []
    # pure: số lệnh ghép và thân hàm đang mở (kw), số `(` đang mở (par), tên hàm đã định nghĩa, IFS đã bị gán
    # case: số case đang mở (`)` của mẫu không đóng subshell); anded: comment vừa đóng mở ngay sau `&&` (`false && # c⏎D=x`:
    # D=x vẫn là vế phải của `&&`)
    kw = par = case = 0
    funcs, ifs_dirty, anded = set(), False, False
    parts = re.split("(" + SPLIT.pattern + ")", marked)
    for i, seg in enumerate(parts):
        if i % 2:  # dấu tách: lấy dấu đầu tiên không phải xuống dòng (bash cho xuống dòng ngay sau &&, ||, |)
            if sep in (None, "\n"):
                sep = seg
            if comment and seg == "\n":
                # Hết comment. Comment ngay sau `||`/`|` không ngắt chuỗi: lệnh dòng sau vẫn là vế phải của `||` hay của ống
                comment = False
                anded = csep == "&&"
                if csep in ("||", "|"):
                    sep = csep
            continue
        seg = seg.strip()
        if not seg:
            continue
        raw = re.sub(r"\0(\d+)\0", unkeep, seg)
        # `#` đầu từ mở comment: ở đầu phần (kể cả comment exact cất trong kho) hay giữa phần (bản che nháy; chế độ shell_c
        # không che nên `#` trong nháy cũng tính: chỉ làm mất thư mục cd, không bớt nghi ngờ).
        commented = comment
        if not comment and (raw.lstrip("({ ").startswith("#") or re.search(r"(?:^|[\s()])#", seg)):
            comment, csep = True, sep if raw.lstrip("({ ").startswith("#") else None
        # Đoạn có toán tử heredoc đưa vào shell: bỏ SNAP rồi đọc như cũ, ghi env trước và sau phép gán của đoạn, và env của
        # shell con: env trước đoạn cộng phép gán ở phần trước SNAP (gán tạm của lệnh nhận thân, có cả khi lệnh ở trong ống).
        snapped = scoped and not raw_marks and SNAP in raw
        if snapped:
            op = raw[:raw.index(SNAP)]
            seg, raw, pre = seg.replace(SNAP, "").strip(), raw.replace(SNAP, "").strip(), env
            if not seg:
                snap, pre = (pre, pre, pre), None
                continue
        mark_only = scoped and not raw.strip(OPEN + OPEN_RAW + CLOSE + NOT_LAST)
        # pipe_scope (PR #8): một khâu của ống chạy ở shell con, phép gán và cd trong đoạn ngay trước hay ngay sau `|`
        # không tới khâu sau hay lệnh sau ống, còn phép gán sau `&&` vẫn áp: `true && D=/srv/⏎x | D=/tmp/w/⏎rm -rf ${D}src`
        # xoá /srv/src (cách đọc chặt bỏ cả D=/srv/, cách đọc lỏng nhận D=/tmp/w/). Đoạn ngay sau `||` chỉ chạy khi lệnh
        # trước lỗi: thư mục thành không biết, biến nó gán thành chưa biết.
        piped = pipe_scope and not mark_only and (sep == "|" or parts[i + 1:i + 2] == ["|"])
        maybe = pipe_scope and not mark_only and sep == "||"
        # Chỉ `&&` giữ thư mục: sau `;`, `||`, xuống dòng lệnh vẫn chạy khi cd lỗi, `|` chạy ở shell con. Riêng đoạn đầu
        # của thân heredoc đưa vào shell (sau OPEN; không dấu thì sau shell trơn) chạy trong shell đó, ở thư mục của nó.
        if not mark_only:
            inherit = inherit or not scoped and sep == "\n" and bool(out and LOCAL_SHELL.match(out[-1][0]))
            if sep != "&&" and not inherit:
                ctx = ""
            inherit = False
        # Gán sau `&&`, `||` có thể không chạy; trong ống (`|` trước hay sau) hay chạy nền (`&`) thì chạy ở shell con.
        background = re.search(r"[^<>|&]&(?![>&])", seg)
        detached = sep in ("&&", "||", "|") or parts[i + 1:i + 2] == ["|"] or background
        opens = re.match(r"[({\s]*", seg).group().replace(" ", "").replace("\t", "") if strict_assign else ""
        closes = re.findall(r"(?:^|[\s;])\}(?=[\s;&|)]|$)|\)", seg) if strict_assign else []
        closes = closes[seg.count("$(") + seg.count("$(("):]  # bỏ `)` đóng `$(…)`, `$((…))`
        if strict_assign and not groups and (sep in (None, ";", "\n") or bg) and not mark_only:
            lst = env  # mở danh sách mới ở ngoài mọi nhóm
        if strict_assign and background and not groups and not opens and not closes:
            env = dict(lst)  # `D=x && a & rm $D`: cả danh sách trước `&` chạy nền, lệnh sau `&` thấy env lúc mở danh sách
        groups += [(o, dict(env)) for o in opens]
        bg = bool(background)
        lone = sep in (None, ";", "\n") and not anded  # pure: dấu ngắt thật trước đoạn là đầu lệnh, `;` hay xuống dòng
        if not raw.lstrip("({ ").startswith("#"):
            anded = False
        after_or_pipe, sep = sep in ("||", "|"), None
        # strict: trong thân <<EOF, biến đã được shell cha thay (pinned), không theo phép gán trong thân. Bản so mẫu thay bằng
        # env lúc mở thân như bản trước (mẫu khớp như cũ); bản đầy đủ (benign_delete đọc) chỉ thay biến có cùng giá trị tại
        # toán tử và lúc mở thân, nên không tin giá trị nào mà bản trước không tin. Bản so mẫu thứ hai (plain2) thay như bash
        # (expand_body): `$X` bằng env tại toán tử, `\$X` bằng env của shell con; khác bản so mẫu thì thành một đoạn phụ cùng
        # bản đầy đủ, nên mẫu so trên cả hai mà đoạn cũ giữ nguyên. Biến là cờ hay tên lệnh (`rm $O /x`, `\$C -rf /x`) chỉ
        # khớp mẫu khi thay đúng giá trị.
        pin = pinned[-1] if pinned else None
        shown, values = pin[:2] if pin else (env, env)
        if frozen or pin:  # thân <<EOF: `\$` là `$` chữ, shell cha không thay; shell con thay bằng env không biết.
            # Chỉ thay biến ở các mảnh giữa những `\$` lẻ: không cần chỗ giữ nên không phụ thuộc ký tự có trong lệnh
            full = "".join(x if k % 2 else expand(x, values) for k, x in enumerate(re.split(r"((?<!\\)(?:\\\\)*\\\$)", raw)))
        else:
            full = expand(raw, values)
        plain = expand(re.sub(r"\0\d+\0", '""', seg), shown)
        plain2 = expand_body(re.sub(r"\0\d+\0", '""', seg), pin[2], pin[3]) if pin else plain
        kid = pin[3] if pin else {}  # phép gán áp cả cho env của shell con; ngoài thân <<EOF thì vào một dict bỏ đi
        if shell_c:
            plain, plain2 = re.sub(r"[\"']", " ", plain), re.sub(r"[\"']", " ", plain2)
        assigns = not strict_assign or not detached and ASSIGN_STMT.match(re.sub(r"(?:^|\s)#.*", "", seg.lstrip("({ ")))
        before = (dict(env), ctx) if piped else None
        # strict: phép gán trong một khâu của ống chạy ở shell con (khâu cuối có thể không, lastpipe), sau `||` có thể không
        # chạy: không biết giá trị
        forget = strict and (after_or_pipe or parts[i + 1:i + 2] == ["|"])
        sure = True
        if pure and not mark_only:
            # Đoạn đã che nháy, bỏ comment cuối (exact cất comment như chuỗi); mã của đoạn bỏ comment, nháy và `\`
            stmt = re.sub(r"\s*\0(\d+)\0\s*$", lambda m: "" if unkeep(m).startswith("#") else m[0], seg)
            code = re.sub(r"[\"'\\]", "", re.sub(r"\0(\d+)\0", lambda m: "" if unkeep(m).startswith("#") else unkeep(m), seg))
            cont = i >= 2 and bool(re.search(r"(?<!\\)(?:\\\\)*\\$", parts[i - 2]))  # `echo a\; D=x`: `;` là chữ
            sure = (lone and not commented and not cont and not ifs_dirty and kw == 0 and par == 0
                    and parts[i + 1:i + 2] != ["|"] and not re.search(r"[(){}&]", stmt) and bool(PURE_STMT.match(stmt)))
            if "(" in stmt or "function" in stmt:
                for f1, f2 in FUNC_DEF.findall(stmt):
                    funcs.add(f1 or f2)
            words = [w for w in re.split(r"[\s();&|<>`]+", code) if w]
            # Hàm trùng tên lệnh của phép gán thuần (`export() {`), hay lệnh đầu đoạn qua biến khi đã có hàm (`$F`): có thể
            # là lời gọi hàm
            sure = sure and not (funcs & set(words[:1])) and not (funcs and words[:1] and re.search(r"[$`]", words[0]))
            if not commented:
                opened = COMPOUND_OPEN.findall(stmt)
                kw += len(opened)
                case += opened.count("case")
                if COMPOUND_CLOSE.match(stmt) and not cont:  # `echo a\; fi`: `fi` là chữ, không đóng lệnh ghép
                    kw = max(kw - 1, 0)
                    case = max(case - stmt.startswith("esac"), 0)
                # Trong case, `)` có thể là của mẫu (`a)`): không trừ, chỉ làm biến thành không biết lâu hơn
                par = max(par + stmt.count("(") - (0 if case else stmt.count(")")), 0)
            toks = [t for t in re.split(r"[\s(){};&|<>!`]+", code) if t]
            if re.search(r"(?<![\w$])(?<!\$\{)IFS(?!\w)", code):
                ifs_dirty = True
            called = funcs & (set(toks) | set(words)) or (funcs and words[:1] and re.search(r"[$`]", words[0]))
            if ifs_dirty or (not sure and called):
                for x in [env, kid] + (saved if ifs_dirty else []) + [y for p in pinned if p for y in p]:
                    own(x, not ifs_dirty)
                    x.clear()  # sau IFS cả env đã chụp (thân heredoc, phạm vi lồng) cũng thành không biết
            elif not sure:
                drop = set(re.findall(r"\$\{#?([A-Za-z_]\w*):?=", code))
                flags = list(itertools.takewhile(lambda t: t.startswith("-"), toks[1:]))
                if not (toks[:1] == ["unset"] and any("f" in t for t in flags)):  # `unset -f D` chỉ bỏ hàm
                    named = bool(set(toks) & NAME_FLAGS)
                    for t in toks:
                        m = IDENT.match(t)
                        if m and (m.end() == len(t) or t[m.end()] in "=+["):
                            drop.add(m[0])
                        elif named and re.fullmatch(r"-[A-Za-z]+", t):
                            drop.update(t[k:] for k in range(1, len(t)))
                for name in drop:
                    if name in env:  # chỉ chép (own) khi thật sự đổi env
                        own(env)
                        env.pop(name)
                    kid.pop(name, None)
        tail = parts[i][len(parts[i].rstrip()):][:1]  # ký tự trắng đầu tiên mà strip đã cắt ở cuối đoạn (assigned)
        for am in ((ASSIGN_EMPTY if pure else ASSIGN).finditer(full) if assigns and not frozen and sure else ()):
            name, val = am.groups()
            own(env)
            if forget:
                env.pop(name, None)
                kid.pop(name, None)
            else:
                if esc2:  # cách đọc esc2: tới hai ký tự sau giá trị, giá trị ở cuối đoạn thêm ký tự trắng strip đã cắt
                    after = full[am.end(2):am.end(2) + 2]
                    if am.end(2) + len(after) == len(full):
                        after = (after + tail)[:2]
                    env[name] = kid[name] = assigned_esc2(val, after)
                else:
                    env[name] = kid[name] = assigned(val, full[am.end(2):am.end(2) + 1] or tail)
        # Cách đọc esc2, `E=$D` (giá trị chỉ là một biến, không nháy): bash gán nguyên giá trị, kể cả khoảng trắng cuối, mà full
        # đã thay biến nên ASSIGN dừng trước khoảng trắng đó (reviewer PR #104 lần hai: `D=/tmp/w/\ ; E=$D; rm -rf ${E}src`).
        for am in ((ASSIGN_EMPTY if pure else ASSIGN).finditer(raw)
                   if esc2 is True and assigns and not frozen and sure and not forget else ()):
            ref = re.fullmatch(r"\$\{?([A-Za-z_]\w*)\}?", am[2])
            if ref and values.get(ref[1], "")[-1:] in (" ", "\t") and am[1] in env:
                env[am[1]] = kid[am[1]] = values[ref[1]]
        # Cách đọc esc2=2 (cộng thêm sau esc2, reviewer PR #106, #108): giá trị ghép biến với chữ, nháy (`E=x$D`, `E=$D$D`,
        # `E=$D'x'`, D trong nháy kết thúc bằng khoảng trắng) tính bằng esc2_word, khi kết quả có khoảng trắng. Chỉ khi ASSIGN
        # phủ trọn từ (`E="$D"\ ` thì không: ASSIGN dừng ở nháy đóng), và chỉ phép gán sau cùng của mỗi tên trong đoạn
        # (`E=x$D E=/tmp/q`: E là /tmp/q như lượt trên full đã ghi; reviewer PR #108 lần hai).
        ams = list((ASSIGN_EMPTY if pure else ASSIGN).finditer(raw)) if esc2 == 2 and assigns and not frozen and sure \
            and not forget else []
        last = {am[1]: i for i, am in enumerate(ams)}
        for i, am in enumerate(ams):
            val = esc2_word(am[2], values) if last[am[1]] == i and am[1] in env and \
                raw[am.end(2):am.end(2) + 1] in ("", " ", "\t", "\n", ";", "&", "|", ")") else None
            if val is not None and (" " in val or "\t" in val):
                env[am[1]] = kid[am[1]] = val
        if snapped:
            temp = {t[1]: assigned(t[2], x[t.end(2):t.end(2) + 1]) for x in (expand(op, values),) for t in ASSIGN.finditer(x)}
            snap, pre = (pre, env, {**pre, **temp} if temp else pre), None  # các dict của snap chỉ bị đọc
        if before:  # khâu của ống: phép gán trong đoạn không ra ngoài. Trả env trước khi `)` đóng nhóm lấy env lúc mở nhóm
            env = before[0]
        for _c in closes:  # subshell đóng, hay nhóm chạy nền: phép gán bên trong không ra ngoài
            o, at = groups.pop() if groups else ("(", dict(lst))
            if o == "(" or background:
                env = at
        if strict_assign and background and not groups and (opens or closes):
            env = dict(lst)
        head, lead = full.lstrip("({ "), plain.lstrip("({ ")
        if strict:
            # Tên lấy từ bản đầy đủ đã bỏ ký tự nháy, tách cả ở redirection: `read D<<</etc`, `printf -v "D"`, `unset 'D'`.
            # Cờ -f của unset chỉ tìm ngoài nháy và comment như trước: `unset D # -f` vẫn làm D rỗng.
            words = set(re.split(r"[\s(){}!<>;&|]+", re.sub(r"[\"']", "", full)))
            if EVAL.search(lead):
                own(env)
                env.clear()
                kid.clear()
            elif words & SETS_NAMES or (words & {"printf", "wait"} and any(w[:2] in ("-v", "-p") for w in words)):
                for word in words | {w[2:] for w in words if w[:2] in ("-v", "-p")}:  # `printf -vD`: tên dính cờ
                    own(env)
                    env.pop(word, None)
                    kid.pop(word, None)
            elif "unset" in words and not any(w[:1] == "-" and "f" in w for w in re.split(r"[\s(){}!]+", plain)):
                own(env)
                env.update(dict.fromkeys(filter(IDENT.fullmatch, words), ""))
                kid.update(dict.fromkeys(filter(IDENT.fullmatch, words), ""))
        m = CD.match(head)
        if m and m.group(2).strip().strip("\"'") not in ("-", ""):
            target = m.group(2).strip().strip("\"'")
            # Chỉ tin đích một token, không mở bằng `-` (kể cả "-L") hay `+` (pushd +1 xoay ngăn xếp), không còn `$` hay backtick
            # sau khi thay biến đã biết, không có `..` (kể cả .'.', .\.), cd không ngay sau `||` (`(a || cd x) && rm` bỏ qua
            # cd khi a thành công) hay `|` (cd chạy ở shell con của ống): còn lại không biết thư mục
            if CD_WORD.match(lead) and not after_or_pipe and not commented and not target.startswith(("-", "+")) \
                    and not re.search(r"[$`]", target) and ".." not in re.sub(r"[\"'\\]", "", target):
                ctx = target if is_absolute(target) else (ctx + "/" + target)
            else:
                ctx = ""
        elif m or full[:1] in "({" or re.match(r"^(cd|popd|pop-location|pushd|set-location|sl)\s*(-\s*)?$", head, re.IGNORECASE):
            ctx = ""  # cd không tham số, cd - (kể cả "-"), popd, subshell: không còn biết thư mục
        if CHDIR.search(lead[len(m.group(1)):] if m else lead):
            ctx = ""  # đổi thư mục không ở dạng cd đơn đầu đoạn: không biết thư mục
        # Từ có nháy hay `\` (tách theo khoảng trắng ngoài nháy: `c"d"` là một từ) mà bỏ nháy và `\` đi thì thành tên lệnh
        # đổi thư mục (`"cd"`, `'cd'`, `c\d`, `$'cd'`, `"."` đầu đoạn): bash vẫn chạy lệnh đó, CHDIR (bản che nháy) không thấy.
        # Từ có `$'…'` chứa `\` (escape ANSI-C: `$'\x63d'` là cd) thì không biết tên lệnh.
        for k, word in enumerate(seg.lstrip("({ ").split()):
            word = re.sub(r"\0(\d+)\0", unkeep, word)
            name = re.sub(r"\$?[\"']|\\", "", word)
            if name != word and (re.fullmatch(CHDIR_NAMES, name, re.IGNORECASE) or (name == "." and k == 0)
                                 or re.search(r"\$'[^']*\\", word)):
                ctx = ""
        if BACKGROUND.search(seg):
            ctx = ""  # `cd x && a & b`: cả `cd x && a` chạy nền ở shell con, b chạy ở thư mục cũ
        if plain2 != plain and CHDIR.search(plain2.lstrip("({ ")):
            ctx = ""  # thân <<EOF: tên lệnh qua biến là cd (`$C /`, `\$C /`): không biết thư mục
        if not mark_only:
            if plain2 != plain:  # đoạn phụ đứng trước: out[-1] (LOCAL_SHELL đọc ở dấu mở thân) vẫn là đoạn như cũ
                out.append((plain2, full, ctx, "$" in raw))
            out.append((plain, full, ctx, "$" in raw))
            # bản ứng viên (candidates): suspicious_labels so sau đoạn gốc; budget[0] là số byte còn được sinh cho bản ứng
            # viên thật, budget[1] cho bản `-rf` của tên không biết ở vị trí cờ của rm (unknown_flags).
            if cands is not None and extra is not None and "$" in raw:
                for i, cs in enumerate((cands, unknown_flags(raw, cands))):
                    n = budget[i] // (len(seg) + len(raw) + 1) if budget else SCAN_CAP
                    if not cs or n <= 0:
                        continue
                    vs = variants(seg, raw, store, cs, n, budget[i] if budget else None)
                    if budget:
                        budget[i] -= sum(len(vp) + len(vf) for vp, vf in vs)
                    extra += [(re.sub(r"[\"']", " ", vp) if shell_c else vp, vf, ctx, True) for vp, vf in vs]
        if before:
            ctx = before[1]
        elif maybe:
            ctx = ""
            # Biến mà đoạn nêu thành chưa biết, kể cả ở cách đọc chặt (đoạn sau `||` không gán gì): thêm nghi ngờ thay vì
            # giữ giá trị cũ; cách đọc exact không pipe_scope vẫn trong phép hợp nên không mất nhãn nhờ giá trị cũ.
            for name, _val in ASSIGN.findall(full):
                own(env)
                env.pop(name, None)
        if re.search(r"[)}]", seg):
            ctx = ""  # subshell, nhóm hay $( ) vừa đóng: thư mục cd bên trong không còn áp dụng
        # Dò dấu trên raw: nháy lẻ trong thân (`# don't`) ghép với nháy sau EOF có thể nuốt dòng dấu vào một chuỗi.
        # scoped=False không đặt dấu: byte \x01–\x04 có sẵn trong lệnh là ký tự thường như ở 6f32d5a.
        for mark in (re.findall("[" + OPEN + OPEN_RAW + CLOSE + NOT_LAST + "]", raw) if scoped else ()):
            if mark == CLOSE:  # biến chỉ gán trong thân là rỗng ở shell cha, biến có từ trước lấy lại giá trị đã chụp
                # Thân không đổi env (vẫn là env đã chụp), hay không thêm tên nào (cùng tên, cùng thứ tự): kết quả chính là
                # env đã chụp, khỏi dựng lại (2.4)
                back = saved.pop() if saved else {}
                ctx, env, inherit, frozen = "", back if back is env or list(back) == list(env) else \
                    {**dict.fromkeys(env, ""), **back}, False, False
                if pinned:
                    pinned.pop()
            elif mark == NOT_LAST:
                inherit = False
            else:  # thân chạy ở shell con: thừa hưởng thư mục nếu là shell cục bộ, biến gán trong thân không ra ngoài.
                # <<'EOF' không được shell cha thay biến: biến của shell cha là rỗng trong thân, trừ biến đã export (cách
                # đọc scoped=False và parent_env thấy chúng). parent_env: shell cha thay biến trong thân <<EOF trước, gán
                # trong thân không đổi phép thay. Env của thân chụp ở toán tử heredoc (SNAP), trước lệnh sau toán tử trên
                # dòng mở: <<EOF không thấy gán tạm trước lệnh (shell cha thay), <<'EOF' thấy (shell con nhận gán tạm).
                # exact: phạm vi lồng nhau (bash -c trong bash -c hay trong thân heredoc) chụp env thành ngăn xếp; cách
                # đọc cũ chỉ nhớ phạm vi mở sau cùng như 2f68e61
                saved = (saved if exact else []) + [env]
                if strict:
                    # Phạm vi lồng trong thân <<EOF vẫn theo giá trị của shell cha ngoài cùng, với bản chép env của shell con
                    # (phép gán trong phạm vi lồng không ra ngoài). Thân <<EOF: shell cha thay bằng env tại toán tử (SNAP),
                    # trước gán tạm và lệnh sau toán tử trên dòng mở; biến có giá trị khác lúc mở thân (giá trị bản trước
                    # dùng) thì bản đầy đủ không thay. Shell con bắt đầu với env tại toán tử cộng gán tạm của lệnh nhận thân
                    # (snap[2]; lệnh sau toán tử chưa chạy), coi như mọi biến đã export. SNAP có thể đứng trước thân -c gỡ ra
                    # sau toán tử: dấu mở của thân -c không bỏ nó.
                    # Bộ ba đầu của pinned chỉ bị đọc (và bị xoá cả khi IFS đổi), nên dùng chung được: env tại toán tử bằng env
                    # lúc mở thân (thường gặp) thì bản lọc theo giá trị chính là bản chép của env tại toán tử, khỏi so từng
                    # biến (2.4: vài nghìn biến × vài trăm heredoc).
                    at, top = snap[0] if snap else env, pinned[-1] if pinned else None
                    if top:
                        pinned.append(top[:3] + (dict(top[3]),))
                    elif mark == OPEN and at is env:
                        same = dict(env)
                        pinned.append((same, same, same, dict(snap[2] if snap else env)))
                    elif mark == OPEN:
                        same = dict(at) if at == env else {k: v for k, v in at.items() if env.get(k) == v}
                        pinned.append((dict(env), same, same if at == env else dict(at), dict(snap[2] if snap else env)))
                    else:
                        pinned.append(None)
                # Chỉ dựng env của thân một lần (blank thắng parent_env như trước)
                if blank and mark == OPEN:
                    env = {}
                elif parent_env and snap:
                    env = dict(snap[1] if mark == OPEN_RAW else snap[0])
                else:
                    env = dict.fromkeys(env, "") if mark == OPEN_RAW and not parent_env else env  # saved giữ chung
                if mark == OPEN or not strict:
                    snap = None
                frozen = parent_env and mark == OPEN
                inherit = bool(out and LOCAL_SHELL.match(out[-1][0]))
    return out


def is_absolute(p):
    return bool(re.match(r"^([/\\~]|[A-Za-z]:|\$home\b|\$env:|%)", p, re.IGNORECASE))


def under_temp(p):
    low = p.replace("\\", "/").lower()
    temps = ["/tmp/", "/var/tmp/", "%temp%", "%tmp%", "$env:temp", "$env:tmp", "/appdata/local/temp/"]
    for v in ("TMPDIR", "TEMP", "TMP"):
        if os.environ.get(v):
            temps.append(os.environ[v].replace("\\", "/").lower().rstrip("/") + "/")
    return any(t in low + "/" for t in temps)


def benign_path(p):
    parts = [x.lower() for x in re.split(r"[\\/]+", p) if x]
    return under_temp(p) or any(x in BENIGN_NAMES for x in parts)


def agent_worktree(p):
    """p là đường ghi trọn trong worktree tạm của subagent, sau agent-<hex> không có thành phần `.`
    (`..` ở đâu cũng bị benign_delete chặn trước)."""
    m = AGENT_WORKTREE.search(p)
    return bool(m) and "." not in re.split(r"[\\/]", m.group(1))


def brace_alts(t):
    """Các đích bash bung từ brace `{a,b}` trong t (nhiều nhóm, nhóm lồng bung từ trong ra); [t] khi không có nhóm có dấu
    phẩy; None khi không biết (dãy `{a..b}`, quá 64 đích, quá 8 lượt)."""
    out = [t]
    for _ in range(8):
        nxt, changed = [], False
        for x in out:
            m = next((g for g in re.finditer(r"\{([^{}]*)\}", x) if "," in g[1] or ".." in g[1]), None)
            if not m:
                nxt.append(x)
                continue
            if ".." in m[1]:
                return None
            changed = True
            nxt += [x[:m.start()] + alt + x[m.end():] for alt in m[1].split(",")]
        out = nxt
        if len(out) > 64:
            return None
        if not changed:
            return out
    return None


def shlex_quote(x):
    return "'" + x.replace("'", "'\\''") + "'" if x else "''"


def benign_delete(full, ctx, worktree=True, tool="Bash", nested_sh=False, tok=None, ps_comma=True, ps_sq=True):
    """worktree=False: không nhận đích trong worktree agent (đích thật có thể khác đích ghi).
    nested_sh: đoạn PowerShell nằm trong thân `bash -c '…'` hay chạy bởi wsl: văn bản bash, nên chỉ vô hại khi cả PS_TOKEN
    lẫn TOKEN đều thấy vô hại (reviewer PR #110 lần bốn, năm).
    ps_comma=False: đoạn nằm trong thân bash (here-string qua ống vào shell), dấu phẩy là chữ, không tách mảng.
    ps_sq=False: đoạn nằm trong phần nguyên văn sau `--%`, không gộp `''` của nháy đơn."""
    if tok is None:
        if tool == "PowerShell" and nested_sh:
            return (benign_delete(full, ctx, worktree, tool, nested_sh, tok=PS_TOKEN, ps_comma=ps_comma, ps_sq=ps_sq)
                    and benign_delete(full, ctx, worktree, tool, nested_sh, tok=TOKEN, ps_comma=ps_comma, ps_sq=ps_sq))
        tok = PS_TOKEN if tool == "PowerShell" else TOKEN
    # Biến hay lệnh lồng chưa thay được có thể chứa `..`, đường tuyệt đối hay khoảng trắng (tách thành đích khác, kể cả từ
    # token trông như cờ: `-$X`), dù đứng sau thư mục tạm hay tên lành.
    if re.search(r"[$`]", full):
        return False
    raw = tok.findall(full)
    toks = [t.strip("\"'") for t in raw]
    if any(re.split(r"[\\/]", t)[-1].lower() == "xargs" for t in toks):
        return False  # đích đọc từ stdin: không biết
    wsl = False
    while toks and toks[0].lower() in ("sudo", "doas", "wsl", "command", "builtin"):
        wsl = wsl or toks[0].lower() == "wsl"
        toks = toks[1:]
    cmd_style = bool(toks) and toks[0].lower() in ("rd", "del", "erase", "rmdir")  # /s /q là cờ của cmd
    args = toks[1:]
    if not [t for t in args if t and not t.startswith("-") and not (cmd_style and CMD_FLAG.match(t))]:
        return False  # như trước: ngoài cờ không thấy đích nào thì không biết lệnh xoá gì
    end = args.index("--") if "--" in args else len(args)  # sau `--` đầu tiên mọi token là đích, kể cả token mở bằng `-`
    targets = [t for t in args[:end] if t and not t.startswith("-") and not (cmd_style and CMD_FLAG.match(t))]
    targets += [t for t in args[end + 1:] if t]
    if tool == "PowerShell" and tok is PS_TOKEN and not wsl and not nested_sh and ps_comma:
        # Dấu phẩy ngoài nháy ở chế độ đối số tạo mảng: `Remove-Item -Recurse C:\temp\x,C:\src` xoá cả C:\src (2.8). Xét
        # thêm từng phần tử cạnh cả từ (cả từ vẫn xét như trước nên không mất nghi ngờ nào). Thân bash -c, wsl: phẩy là chữ.
        seen = set(targets)  # tra trong set: list targets dài thêm, tra trong nó là bậc hai (reviewer PR #127)
        for r in raw[len(raw) - len(args):]:
            if PS_PCT_TOK.match(r):
                break  # stop-parsing: phần sau chuyển nguyên văn cho lệnh native, phẩy là chữ (reviewer PR #127 vòng ba)
            # `{` trong từ: brace bash đã bung ở dưới (PowerShell có thể đọc `{x,y}` là scriptblock): giữ như main.
            parts = PS_COMMA_ITEM.findall(r) if "," in r and "{" not in r else []
            if (len(parts) > 1 or (parts and parts[0] != r)) and r.strip("\"'") in seen:
                more = [x.strip("\"'") for x in parts if x.strip("\"'")]
                targets += more
                seen.update(more)
    if tool == "PowerShell" and tok is PS_TOKEN and not wsl and not nested_sh and ps_sq:
        # `''` trong nháy đơn là một nháy chữ: `Remove-Item -Recurse 'build''dist'` xoá build'dist, PS_TOKEN tách thành hai
        # đích lành (2.8). Xét thêm cả chuỗi đã gộp cạnh các đích như trước nên không mất nghi ngờ nào.
        targets += [m.group(1)[1:-1].replace("''", "'") for m in PS_SQ_WORD.finditer(full)
                    if m.group(1) and (m.start() == 0 or full[m.start() - 1].isspace() or full[m.start() - 1] == ",")]
    # rm của BSD/macOS (getopt POSIX, không hoán vị) thôi nhận cờ ở toán hạng đầu tiên: mọi token sau đó là đích, kể cả
    # `-x` và `--`. Lấy hợp với cách đọc GNU ở trên. Không áp cho cmd và PowerShell (`rm x -Recurse` là Remove-Item), trừ qua wsl.
    if not cmd_style and (tool != "PowerShell" or wsl):
        i = 0
        while i < len(args) and args[i].startswith("-") and args[i] not in ("-", "--"):
            i += 1
        if args[i:i + 1] != ["--"]:  # `--` trước toán hạng đầu: đích là các token sau nó, như cách đọc GNU
            targets += [t for t in args[i:] if t]
    worktree = worktree and not any(PS_NAMED.match(t) for t in toks)
    for t in targets:
        u = re.sub(r"\\(.)|[\"']", r"\1", t)  # bỏ nháy và `\` như bash: `.'.'`, `.\.` là `..`
        if ".." in re.split(r"[\\/]+", t) or ".." in re.split(r"[\\/]+", u):
            return False
        if worktree and agent_worktree(t):
            continue
        if t.endswith("/"):
            return False  # rm đi theo symlink ở thành phần cuối: xoá nội dung thư mục mà link trỏ tới, tên nào cũng vậy
        if "{" in t:
            # Brace bash bung trước khi rm chạy: `{/tmp/a,/}` có /tmp/ mà vẫn xoá / (2.8). Bung các nhóm `{a,b}` (cả lồng)
            # rồi xét từng đích. Không biết (không vô hại): dãy `{a..b}`, quá 64 đích, nháy hay `\` trong đích (bash bỏ
            # chúng, `}` trong nháy là chữ; reviewer: `node_modules{\x,}` là node_modulesx), hay còn `{…,…}` không bung được.
            alts = brace_alts(t)
            if alts is None or re.search(r"[\\\"']", t) or (alts == [t] and re.search(r"\{[^}]*,", t)):
                return False
            if alts != [t]:
                # `--`: đích mở bằng `-` sau bung (`{-src,/tmp/a}` sau `--`) vẫn là đích.
                if not benign_delete("rm -- " + " ".join(shlex_quote(x) for x in alts), ctx, worktree, tool, tok=tok,
                                     ps_comma=ps_comma, ps_sq=ps_sq):
                    return False
                continue
        if benign_path(t):
            continue
        # Chỉ tin thư mục cd khi đích chắc là tương đối và ở trong thư mục đó. Brace, extglob (`{a,/}`, `+(.)`; biến, lệnh lồng
        # đã loại ở đầu hàm): bash thay trước khi rm chạy, có thể thành đường tuyệt đối hay có `..`. Glob khớp được `..` ở
        # bash < 5.2 (chưa có globskipdots): `?`, `[` ở bất kỳ đâu, hay thành phần mở bằng `.` có `*` (`.?/.?/home`,
        # `.[.]/src`, `.*/src`); `*.o` vẫn tin được.
        rel = not is_absolute(t) and not is_absolute(u) and not re.search(r"[$`{(?\[]", t) \
            and not any(x.startswith(".") and "*" in x for x in re.split(r"[\\/]+", u))
        if rel and ctx and benign_path(ctx):
            continue
        return False
    return True


def as_rm(label, full, ctx):
    """(lệnh rm, thư mục) xoá đúng những đích mà đoạn `find … -delete` hay `git worktree remove` full xoá, để benign_delete
    xét; None khi không biết đích."""
    toks = TOKEN.findall(TAIL_REDIRECT.sub("", full))
    names = [t.strip("\"'") for t in toks]
    if label == FIND_LABEL:
        i = next((i for i, t in enumerate(names) if re.split(r"[\\/]", t)[-1].lower() == "find"), None)
        if i is None or "-L" in names or "-follow" in names:  # đi theo symlink: đích thật ở ngoài đường đã ghi
            return None
        rest = itertools.dropwhile(lambda t: t in ("-H", "-P"), toks[i + 1:])
        paths = list(itertools.takewhile(lambda t: t[0] not in "-(!\\", rest)) or ["."]
    else:
        i = next((i for i, t in enumerate(names) if t == "remove"), len(names))
        paths = [t for t in toks[i + 1:] if not t.startswith("-")]
        ctx = "" if "-C" in names[:i] else ctx
    return ("rm -rf -- " + " ".join(paths), ctx) if paths else None


def reading_key(cmd, tool, combo, bodies):
    """Lớp của một tổ hợp tham số segments (combo: join, scoped, parent_env, comments, raw_marks, strict_assign,
    empty_body, blank, exact, pipe_scope, strict, pure, bash): hai tổ hợp cùng lớp cho cùng danh sách đoạn. bodies: bộ đệm chuỗi b của
    một lệnh.

    Vòng tách đoạn của segments chỉ đọc chuỗi b (lệnh sau keep_shell_heredocs, nối dòng, gỡ thân -c: tính y như các bước
    đầu của segments, sửa ở đó thì sửa cả ở đây) và các tham số dưới đây; join, empty_body chỉ tác động qua b. Lớp bỏ qua
    tham số khi b cho thấy nó không đổi được đoạn nào:
    - strict_assign, blank, parent_env (ngoài SNAP đã ở b) chỉ đổi env, mà env chỉ vào đoạn qua expand, chỉ thay sau `$`.
      parent_env, blank cũng chỉ tác động ở dấu mở thân.
    - exact (ngoài b) che comment như chuỗi, che nháy theo vùng giữa các byte dấu \\x01–\\x04, chồng env ở dấu mở. Không
      `#` và byte dấu thì che như comments=False. comments: hai cách che nháy chỉ khác ở `#`.
    - raw_marks (ngoài b) chỉ quyết đoạn có SNAP có được bỏ SNAP không.
    - scoped (ngoài b) đọc byte dấu, và scoped=False cho đoạn ngay sau shell trơn (LOCAL_SHELL) thừa hưởng thư mục: đoạn
      chỉ trông như `bash`, `sh -s`… khi b có "sh" hay có `$` để ghép ra. SNAP ở b khi scoped, không raw_marks thì đi
      cùng dấu mở thân.
    - pipe_scope (PR #8) đổi cả thư mục lẫn env quanh `|` và `||` ngoài b: giữ nguyên trong lớp, không gộp.
    - strict đổi b (HEREDOC_STRICT, SHELL_C_BODY_STRICT, SNAP ở cuối lệnh có toán tử) và, ngoài b, cách che nháy
      (QUOTED_XB) cùng env (read, unset, eval…, gán trong ống, thân <<EOF): giữ nguyên trong khoá đệm b và trong lớp,
      không gộp.
    - pure chỉ đổi env (ngoài b), nhưng theo đếm lệnh ghép, tên hàm, IFS trên cả lệnh: giữ nguyên trong lớp, không gộp.
    - bash đổi b (heredoc, here-string như bash): giữ nguyên trong khoá đệm b và trong lớp, không gộp."""
    join, scoped, parent_env, comments, raw_marks, strict_assign, empty_body, blank, exact, pipe_scope, strict, pure, bash = combo
    join = join and tool != "PowerShell"
    # strict=2 đổi cách che nháy, strict=3 (chỉ bash) thêm cách dò heredoc, here-string (ARITH_XT): b riêng chỉ khi bash
    k = (join, scoped, parent_env, raw_marks, empty_body, exact, strict if bash else bool(strict), bash)
    if k not in bodies:
        b = keep_shell_heredocs(cmd, join, scoped, raw_marks, empty_body, exact, parent_env or strict, strict, bash)
        if strict and scoped and not raw_marks:
            b = snap_to_end(b)
        if join:
            b = LINE_JOIN.sub(r"\1", b)
        bodies[k] = unwrap_shell_c(b, SHELL_C_BODY_STRICT if strict else SHELL_C_BODY) if exact else b
    b = bodies[k]
    dollar, marked = "$" in b, bool(re.search("[" + OPEN + OPEN_RAW + CLOSE + NOT_LAST + "]", b))
    exact = exact and ("#" in b or marked)
    scoped = scoped or not (marked or dollar or "sh" in b)
    return (b, scoped, exact, "#" in b and not exact and comments, scoped and SNAP in b and raw_marks,
            dollar and strict_assign, dollar and (OPEN in b or OPEN_RAW in b) and parent_env, dollar and OPEN in b and blank,
            pipe_scope, strict, pure, bash)


def reading_combos(cmd, tool="Bash"):
    """Mọi tổ hợp tham số segments (join, scoped, parent_env, comments, raw_marks, strict_assign, empty_body, blank,
    exact, pipe_scope, strict, pure, bash) mà suspicious_labels đọc rồi hợp nhãn, cách gần bản cũ trước."""
    # Đọc `\` cuối dòng theo cả hai cách như guard (hỏi thừa chứ không bỏ sót): nối dòng có thể dán dòng sau vào cd hay
    # thân heredoc làm lệnh xoá trông vô hại, nên chỉ được thêm nghi ngờ. Luôn xét cả hai: `\` cuối heredoc chưa đóng cũng bị nối.
    # Thân heredoc đưa vào shell cũng đọc ba cách: như 6f32d5a, phạm vi riêng (scoped), và phạm vi riêng mà thân <<EOF
    # thấy biến của shell cha như lúc mở (parent_env: shell cha thay `$D` trước, gán trong thân không đổi phép thay;
    # `\$D` thì shell con thay, chỉ cách scoped đọc đúng), thân <<'EOF' thấy biến của shell cha như đã export (cách
    # scoped=False cũng vậy nhưng không kéo dòng nên không thấy thân chỉ được đưa vào shell nhờ `\` cuối dòng mở).
    # Che nháy đọc hai cách: như 6f32d5a (comments=False) và biết comment (`# don't` không mở chuỗi nuốt dòng sau).
    # Lệnh có sẵn byte \x01–\x05: cách đọc scoped đọc thêm như 695e799 (raw_marks: byte thành dấu, không SNAP). Bash coi
    # byte là chữ, nhưng dấu giả xoá env bù được lỗi khác làm lệnh xoá trông vô hại (gán tạm, heredoc lồng).
    # Lệnh có NAME=: mọi cách trên đọc thêm phép gán chặt (strict_assign: `D=x true`, `echo D=x`, `false && D=x`,
    # `D=x | true`, `D=x &` không đổi biến). Dò NAME= cả ngay sau `;&|` hay nháy: `true;D=x true` chỉ có `^D=x` cho
    # ASSIGN sau khi segments tách đoạn.
    # Lệnh có heredoc thân rỗng: mọi cách đọc scoped đọc thêm heredoc như 6f32d5a (empty_body=False, thân tới dấu đóng sau).
    # Mỗi cách có thể đọc sai export, thân rỗng, `\` cuối dòng mở, `\$` hay nháy theo hướng làm lệnh xoá trông vô hại,
    # nên chỉ lấy hợp. Cách gần bản cũ xét trước. PowerShell không nối dòng tại `\`.
    # Cách đọc exact (thân bash -c là phạm vi shell con, nháy che theo vùng giữa các dấu, comment che như chuỗi, dòng mở
    # heredoc là dòng logic) xét sau cùng, cũng chỉ lấy hợp: nó cho biến cha là rỗng cả khi đã export hay được cha thay
    # trong nháy kép, và che chữ trong comment (bản nối dòng còn dán dòng sau vào comment), nên có chỗ nghi ít hơn cách cũ.
    # Exact cũng đọc thêm như các cách đọc scoped: raw_marks (lệnh có byte dấu: như PR #5 trước khi byte được trung hoà),
    # strict_assign (lệnh có NAME=), empty_body=False (lệnh có heredoc thân rỗng: như PR #5 trước khi nhận thân rỗng).
    # Cách đọc strict (exact cộng các chỗ đọc sát bash hơn mà exact phải giữ như bản trước) xét sau cùng, chỉ lấy hợp:
    # sửa một cách đọc tại chỗ từng làm mất nhãn ở lệnh mà cách cũ đọc đúng, thêm cách đọc thì không. Nó đọc thêm raw_marks
    # như exact: trước khi byte dấu được trung hoà, nó đọc byte có sẵn thành dấu.
    joins = (True,) if tool == "PowerShell" else (False, True)
    marks = (False, True) if re.search("[" + OPEN + OPEN_RAW + CLOSE + NOT_LAST + SNAP + "]", cmd) else (False,)
    stricts = (False, True) if re.search(r"(?:^|[\s;&|'\"])[A-Za-z_][A-Za-z0-9_]*=", cmd) else (False,)
    empties = (True, False) if any(m["body"] is None for m in heredocs(HEREDOC, cmd)) else (True,)
    combos = [(join, scoped, parent_env, comments, raw_marks, strict_assign, empty_body, False, False, False, False, False,
               False)
              for strict_assign in stricts for comments in (False, True)
              for scoped, parent_env in ((False, False), (True, False), (True, True))
              for raw_marks in (marks if scoped else (False,)) for empty_body in (empties if scoped else (True,))
              for join in joins]
    if re.search(r"<<-?\s*[A-Za-z_]", cmd):  # có heredoc không nháy: thân không đoán biến của shell cha (blank)
        combos += [(join, True, True, True, False, False, True, True, False, False, False, False, False) for join in joins]
    combos += [(join, True, False, True, raw_marks, strict_assign, empty_body, False, True, False, False, False, False)
               for strict_assign in stricts for raw_marks in marks for empty_body in empties for join in joins]
    # Cách đọc thêm của PR #8 (pipe_scope): như exact, nhưng khâu ống là shell con và đoạn sau `||` có thể không chạy.
    # `true && D=/srv/; x | D=/tmp/x/; rm -rf ${D}src` xoá /srv/src: cách đọc chặt bỏ cả phép gán sau `&&`, cách đọc lỏng
    # nhận phép gán trong ống. Thêm cách đọc rồi hợp nhãn nên không bớt nhãn của exact; chỉ đọc khi lệnh có `|`.
    if "|" in cmd:
        combos += [(join, True, False, True, raw_marks, strict_assign, empty_body, False, True, True, False, False, False)
                   for strict_assign in stricts for raw_marks in marks for empty_body in empties for join in joins]
    combos += [(join, True, False, True, raw_marks, False, True, False, True, False, True, False, False) for raw_marks in marks
               for join in joins]
    # Cách đọc pure (strict, biến chỉ đổi theo phép gán thuần chắc chạy ở shell này) xét sau cùng, chỉ lấy hợp: nó làm biến
    # thành không biết ở chỗ strict giữ giá trị (`echo D=x`, `local`, `((D=0))`, lệnh ghép...). Không có `$` thì env không
    # vào đoạn nào: không đọc.
    if "$" in cmd:
        combos += [(join, True, False, True, raw_marks, False, True, False, True, False, True, True, False) for raw_marks in marks
                   for join in joins]
    # Cách đọc bash (strict, nhận heredoc và here-string như bash: port vibrant-pascal 970114a) xét sau cùng, chỉ lấy hợp,
    # với env của strict và của pure. "`<<` này có mở heredoc không, thân tới đâu" sai được theo cả hai hướng (coi là heredoc
    # thì thân nuốt lệnh sau, không coi thì thân thành lệnh), mỗi cách sai ở bộ ca khác. Không có `<<` thì b như strict.
    if "<<" in cmd:
        combos += [(join, True, False, True, raw_marks, False, True, False, True, False, True, pure, True)
                   for pure in ((False, True) if "$" in cmd else (False,)) for raw_marks in marks for join in joins]
        # Cách đọc lồng (bash=2, việc 5 của 2.8): như bash, thêm here-string sau heredoc và thân lồng đọc lại. Không sinh bản
        # ứng viên (không tiêu trần của cách bash, reviewer PR #59).
        combos += [(join, True, False, True, False, False, True, False, True, False, True, False, 2) for join in joins]
    # Cách đọc strict=2 (che nháy biết backtick, QUOTED_XBT) xét sau cùng, chỉ lấy hợp: bản của các cách đọc strict ở trên
    # (trừ bash=2), chỉ khi lệnh có backtick.
    if "`" in cmd and tool != "PowerShell":  # PowerShell: backtick là ký tự thoát, mọi cách strict che bằng QUOTED_PS_X
        combos += [c[:10] + (2,) + c[11:] for c in combos if c[10] is True and c[12] != 2]
        # strict=3: như strict=2 với bash, dò heredoc, here-string bằng ARITH_XT. Cộng thêm, không thay (reviewer PR #105).
        combos += [c[:10] + (3,) + c[11:] for c in combos if c[10] == 2 and c[12] is True]
    # strict=4: như các cách đọc strict với bash, dò heredoc bằng ARITH_XS (heredoc mở và đóng trong lệnh thay thế một dòng
    # có thân rỗng). Cộng thêm, không sinh ứng viên; chỉ khi lệnh có dạng đó (subst_heredoc).
    if tool != "PowerShell" and "<<" in cmd and subst_heredoc(cmd):
        combos += [c[:10] + (4,) + c[11:] for c in combos if c[10] is True and c[12] is True]
    return combos


def suspicious_labels(cmd, patterns, tool="Bash", launch=True, ext=True, bt=True, src=True, cs=True):
    labels = []
    ifs = bool(re.search(r"\bIFS\b", cmd))  # IFS khác: giá trị của biến bị tách thành đích khác
    # Thân shell lồng của lệnh PowerShell (ShBodies): đoạn nằm trong thân là văn bản bash.
    sh = ShBodies(cmd) if tool == "PowerShell" else None
    pct = ps_pct_regions(cmd) if tool == "PowerShell" and "--%" in cmd else []
    hs = (ps_sh_herestrings(cmd) if "@" in cmd else []) + pct if tool == "PowerShell" else []
    # Số lần tra đoạn trong thân here-string hay phần sau `--%`; hết thì coi mọi đoạn có phẩy như trong đó (như main).
    hs_left = [64]

    def in_hs(full):
        if not hs or "," not in full:
            return False
        hs_left[0] -= 1
        return hs_left[0] < 0 or any(full in b for b in hs)
    pct_left = [64]  # như hs_left, cho phần sau `--%` khi gộp `''` của nháy đơn (reviewer PR #129)

    def in_pct(full):
        if not pct or "''" not in full:
            return False
        pct_left[0] -= 1
        return pct_left[0] < 0 or any(full in b for b in pct)
    # Nhiều tổ hợp cho cùng danh sách đoạn (reading_key): chỉ đọc tổ hợp đầu của mỗi lớp, và mỗi đoạn chỉ so mẫu một lần.
    # Đoạn đã so thì so lại không thêm nhãn nào, nên nhãn và thứ tự nhãn y như khi đọc đủ mọi tổ hợp.
    # Bản ứng viên chỉ từ cách đọc bash (lệnh không có `<<` thì strict, cùng b) không pure, không raw_marks; ứng viên lấy từ b
    # của cách đọc đó (thân dữ liệu đã bỏ). Các bản so sau mọi đoạn gốc, trong cùng lượt đọc: không thêm lượt segments.
    bodies, read, segs, extra, budget = {}, set(), [], [], [VARIANT_BUDGET(len(cmd))] * 2
    for combo in reading_combos(cmd, tool):
        key = reading_key(cmd, tool, combo, bodies)
        if key not in read:
            read.add(key)
            cands = candidates(key[0]) if CANDIDATES and "$" in cmd and combo[10] is True and not combo[11] and not combo[4] \
                and (combo[12] or "<<" not in cmd) and combo[12] != 2 else None
            segs += segments(cmd, tool, *combo, cands=cands, extra=extra, budget=budget)
    segs += extra
    # Cách đọc esc2 (reviewer PR #104 lần hai, PR #106): mọi tổ hợp trên, đọc lại với khoảng trắng thoát sau phần trong nháy
    # và `E=$D` giữ khoảng trắng cuối. Cộng thêm, không thay: bản đầu đổi env tại chỗ làm mất nhãn main vẫn báo (reviewer
    # PR #106: `D='/tmp/w/'\ ; E=$D\ ; rm -rf ${E}src`). Không sinh ứng viên. Chỉ chạy khi lệnh có dạng đó (wants_esc2).
    if tool != "PowerShell" and wants_esc2(cmd):
        read2 = set()
        for combo in reading_combos(cmd, tool):
            key = reading_key(cmd, tool, combo, bodies)
            if key not in read2:
                read2.add(key)
                segs += segments(cmd, tool, *combo, esc2=True)
    # Cách đọc esc2=2 (reviewer PR #106, #108): như esc2, lượt `E=$D` thay bằng esc2_word. Cộng thêm sau esc2: bản đầu đổi
    # lượt của esc2 tại chỗ làm mất nhãn main vẫn báo (`D=/tmp/w/\ ; E=$D E=$D$1; rm -rf ${E}src`). Cổng wants_esc2b.
    if tool != "PowerShell" and wants_esc2b(cmd):
        read3 = set()
        for combo in reading_combos(cmd, tool):
            key = reading_key(cmd, tool, combo, bodies)
            if key not in read3:
                read3.add(key)
                segs += segments(cmd, tool, *combo, esc2=2)
    # PowerShell: đọc thêm bản viết lại thân -c theo nháy PowerShell thành `<shell> -c "…"` (ps_rewrite), các tổ hợp exact
    # (thân gỡ thành phạm vi shell con, phần còn lại vẫn che nháy), cộng thêm sau các cách đọc trên. Reviewer PR #110 lần
    # mười một: bỏ che cả lệnh thay vì chỉ thân từng làm mất nhãn; các cách đọc không exact của bản viết lại cũng bỏ che cả
    # lệnh, nên chữ trong echo của thân (`echo 'Remove-Item -Recurse …'`) thành lệnh: báo thừa.
    # Bản eq (shell sau `=` của phép gán cũng ở vị trí lệnh) đọc thêm cạnh bản thường khi hai bản khác nhau.
    rewrites = []
    if tool == "PowerShell":
        # col0: dòng đóng here-string chỉ ở cột đầu, đọc thêm cạnh bản cho phép khoảng trắng như bản trước.
        for cmd2 in (ps_rewrite(cmd), ps_rewrite(cmd, eq=True), ps_rewrite(cmd, col0=True), ps_rewrite(cmd, True, True)):
            if cmd2 is not None and cmd2 not in rewrites:
                rewrites.append(cmd2)
    for cmd2 in rewrites:
        read4, bodies2 = set(), {}
        for combo in reading_combos(cmd2, tool):
            if not combo[8]:
                continue
            key = reading_key(cmd2, tool, combo, bodies2)
            if key not in read4:
                read4.add(key)
                segs += segments(cmd2, tool, *combo)
    done = set()
    for seg in segs:
        if seg in done:
            continue
        done.add(seg)
        plain, full, ctx, subst = seg
        for rx, label in patterns:
            if label in labels or not re.search(rx, plain, re.IGNORECASE):
                continue
            # Đích worktree có được nhờ thay biến thì không tin: gán tạm `D=x lệnh` không đổi biến của shell mà ASSIGN vẫn ghi.
            nested_sh = label == "xoá đệ quy" and tool == "PowerShell" and bool(
                WSL_SEG.match(full) or sh.contains(full))
            if label == "xoá đệ quy" and benign_delete(full, ctx, worktree=not (subst or ifs), tool=tool, nested_sh=nested_sh,
                                                       ps_comma=not (tool == "PowerShell" and in_hs(full)),
                                                       ps_sq=not (tool == "PowerShell" and in_pct(full))):
                continue
            rm = as_rm(label, full, ctx) if label in (FIND_LABEL, WORKTREE_LABEL) else None
            if rm and benign_delete(*rm, worktree=not (subst or ifs)):
                continue
            if label == "xoá nhánh local (-D)" and AGENT_BRANCH_DELETE.search(TAIL_REDIRECT.sub("", full)):
                continue
            labels.append(label)
    if SQL_LABEL not in labels and SQL_DESTROY.search(cmd) and any(SQL_CLIENT.search(seg[0]) for seg in done):
        labels.append(SQL_LABEL)
    for plain, full, _ctx, _subst in done if GH_API_METHOD.search(cmd) else ():
        methods = {m.upper() for m in GH_API_METHOD.findall(full)} if GH_API.search(plain) else set()
        if "DELETE" in methods or ("PUT" in methods and GH_API_MERGE.search(full)):
            labels.append("gh api xoá / merge PR")
            break
    # PowerShell gọi shell bằng `&` với đường trong nháy (ps_launcher, 2.8): đọc thêm bản viết lại thành tên shell trần.
    # Bản nhận vị trí sau `&` (PS_LAUNCH_AMP) đọc thêm khi khác bản thường.
    done3 = set()
    for rx, plain in [(r, p) for p in (False, True) for r in (PS_LAUNCH, PS_LAUNCH_AMP, PS_LAUNCH_NS, PS_LAUNCH_AMP_NS)] \
            if tool == "PowerShell" and launch else ():
        cmd3 = ps_launcher(cmd, rx, plain)
        # Launcher rồi cờ trong nháy (`& '…bash.exe' '-c' '…'`, reviewer PR #123): đọc thêm bản bỏ nháy quanh cờ của bản viết lại.
        for c in (cmd3, ps_quoted_flags(cmd3)) if cmd3 is not None else ():
            if c is not None and c not in done3:
                done3.add(c)
                labels += [x for x in suspicious_labels(c, patterns, tool, launch=False) if x not in labels]
    # Bản của main (ps_launcher_var_main) và bản mở rộng (phạm vi, `${…}`, sau `&&`), đọc cả hai: chỉ cộng thêm (reviewer PR #122).
    for f in (ps_launcher_var_main, ps_launcher_var) if tool == "PowerShell" and launch else ():
        cmd3 = f(cmd)
        for c in (cmd3, ps_quoted_flags(cmd3)) if cmd3 is not None else ():
            if c is not None and c not in done3:
                done3.add(c)
                labels += [x for x in suspicious_labels(c, patterns, tool, launch=False) if x not in labels]
    # Cờ mà SHELL_C không nhận trước -c (ps_flag_norm, 2.8): đọc thêm bản viết lại phần đầu thành `<shell> -c`. Cờ trong nháy
    # (ps_quoted_flags): đọc thêm bản bỏ nháy quanh cờ.
    for f in (ps_flag_norm, ps_quoted_flags_main, ps_quoted_flags) if tool == "PowerShell" and launch else ():
        cmd3 = f(cmd)
        if cmd3 is not None and cmd3 not in done3:
            done3.add(cmd3)
            labels += [x for x in suspicious_labels(cmd3, patterns, tool, launch=False) if x not in labels]
    # Shell khác hay launcher distro theo đường trong nháy (PS_LAUNCH_OTHER, 2.8): ps_launcher viết lại thành tên trần, rồi đọc
    # bản other_sh, distro_run của nó (kèm bản bỏ nháy quanh cờ), như với tên gõ trần.
    for rx, plain in [(r, p) for p in (False, True) for r in (PS_LAUNCH, PS_LAUNCH_AMP, PS_LAUNCH_NS, PS_LAUNCH_AMP_NS)] \
            if tool == "PowerShell" and launch else ():
        cmd3 = ps_launcher(cmd, rx, plain, PS_LAUNCH_OTHER)
        # Kèm bản xuống dòng sau `=` của phép gán (`$r = & '…\fish.exe' -c …`, ps_eq_split).
        for f, base in [(f, b) for b in (cmd3, cmd3 and ps_eq_split(cmd3)) for f in (other_sh, distro_run)] if cmd3 else ():
            cmd4 = f(base) if base is not None else None
            for c in (cmd4, ps_quoted_flags(cmd4)) if cmd4 is not None else ():
                if c is not None and c not in done3:
                    done3.add(c)
                    labels += [x for x in suspicious_labels(c, patterns, tool, launch=False) if x not in labels]
    # Launcher qua biến tới shell khác hay launcher distro (`$k = '…\ksh.exe'; & $k -c …`, 2.8): ps_launcher_var với
    # PS_LAUNCH_OTHER viết lại `& $k` thành tên trần, rồi đọc bản other_sh, distro_run của nó (kèm bản bỏ nháy quanh cờ).
    cmd3 = ps_launcher_var(cmd, PS_LAUNCH_OTHER) if tool == "PowerShell" and launch else None
    for f, base in [(f, b) for b in (cmd3, cmd3 and ps_eq_split(cmd3)) for f in (other_sh, distro_run)] if cmd3 else ():
        cmd4 = f(base) if base is not None else None
        for c in (cmd4, ps_quoted_flags(cmd4)) if cmd4 is not None else ():
            if c is not None and c not in done3:
                done3.add(c)
                labels += [x for x in suspicious_labels(c, patterns, tool, launch=False) if x not in labels]
    # Shell khác hay launcher distro ở vế phải phép gán PowerShell (`$r = ksh -c …`, ps_eq_split, 2.8): đọc thêm bản other_sh,
    # distro_run, other_sh_win của bản xuống dòng sau `=` (kèm bản bỏ nháy quanh cờ).
    eq = ps_eq_split(cmd) if tool == "PowerShell" and launch else None
    for f in (other_sh, distro_run, other_sh_win) if eq is not None else ():
        cmd4 = f(eq)
        for c in (cmd4, ps_quoted_flags(cmd4)) if cmd4 is not None else ():
            if c is not None and c not in done3:
                done3.add(c)
                labels += [x for x in suspicious_labels(c, patterns, tool, launch=False) if x not in labels]
    # Shell khác gọi bằng -c (other_sh, 2.8): đọc thêm bản viết lại tên thành bash, đủ mọi bước đọc (launch=True một lần).
    # other_sh_win (đường kiểu Windows, `\ksh`) đọc cạnh bản của main.
    for f in (other_sh, distro_run, other_sh_win, quoted_cmd) if launch else ():
        # PowerShell không chạy chuỗi đứng đầu câu lệnh (`'bash' -c …` là lỗi cú pháp; gọi phải qua `&`, ps_launcher đọc).
        if f is quoted_cmd and tool == "PowerShell":
            continue
        cmd3 = f(cmd)
        if cmd3 is not None and cmd3 not in done3:
            done3.add(cmd3)
            labels += [x for x in suspicious_labels(cmd3, patterns, tool, launch=True, ext=False) if x not in labels]
    # Tiền tố có giá trị (`sudo -u x ksh -c …`, `env FOO=1 'rm' …`, 2.8): other_sh_ext, quoted_cmd_ext đọc cạnh bản của main theo
    # một chuỗi cố định (bỏ nháy tối đa hai lượt, như `sudo -u 'x' 'rm'`, rồi shell khác), launch=False: đặt chúng vào vòng
    # launch=True ở trên nhân số lần đọc lại (lệnh 70 KB: 37 lên 537 lần, 9 lên 131 giây; reviewer PR #136).
    # Chỉ ở tầng đầu (ext): bản quoted_cmd của main bỏ nháy cả chuỗi rỗng là giá trị cờ (`sudo -p '' grep ksh` thành `sudo -p  grep
    # ksh`), đọc tiền tố mở rộng trên đó thì `-p` ăn grep và ksh thành shell (reviewer PR #136 lần bốn).
    if launch and ext:
        q1 = quoted_cmd_ext(cmd) if tool != "PowerShell" else None
        q2 = quoted_cmd_ext(q1) if q1 is not None else None
        for c in (other_sh_ext(cmd), q1, q1 and other_sh_ext(q1), q2, q2 and other_sh_ext(q2)):
            if c and c not in done3:
                done3.add(c)
                labels += [x for x in suspicious_labels(c, patterns, tool, launch=False) if x not in labels]
    # Tên shell khác ngoài OTHER_SH và `fish --command` (other_sh_more, 2.8): đọc một lần ở tầng đầu, đủ mọi bước đọc (launch=True,
    # không ext). Đặt vào vòng launch=True ở trên thì mỗi bản viết lại lại chạy cả vòng, số lần đọc nhân theo mọi thứ tự áp các
    # hàm (lệnh trộn 38 lên 173 lần, lệnh 69 KB 19 lên 95 giây; reviewer PR #137).
    c = other_sh_more(cmd) if launch and ext else None
    if c and c not in done3:
        done3.add(c)
        labels += [x for x in suspicious_labels(c, patterns, tool, launch=True, ext=False) if x not in labels]
    # Shell khác đọc stdin (other_sh_stdin, 2.8): đọc một lần ở tầng đầu, launch=False (một lần đọc, không nhân số lần đọc lại).
    c = other_sh_stdin(cmd) if launch and ext else None
    if c and c not in done3:
        done3.add(c)
        labels += [x for x in suspicious_labels(c, patterns, tool, launch=False) if x not in labels]
    # Ống vào shell theo đường hay qua tiền tố (pipe_sh_path, 2.8): như other_sh_stdin, một lần đọc ở tầng đầu, launch=False.
    c = pipe_sh_path(cmd) if launch and ext else None
    if c and c not in done3:
        done3.add(c)
        labels += [x for x in suspicious_labels(c, patterns, tool, launch=False) if x not in labels]
    # Lệnh sau find -exec (find_exec, 2.8): một lần đọc ở tầng đầu, đủ mọi bước đọc (launch=True, không ext) để `-exec ksh -c`
    # qua other_sh và `-exec 'rm'` qua quoted_cmd.
    c = find_exec(cmd) if launch and ext and tool != "PowerShell" else None
    if c and c not in done3:
        done3.add(c)
        labels += [x for x in suspicious_labels(c, patterns, tool, launch=True, ext=False) if x not in labels]
        # Lệnh sau -exec là su/runuser/sg/script -c, watch, sg GROUP 'CMD' hay có tiền tố mở rộng (`runuser -u x --`): lần đọc trên
        # dùng ext=False nên viết lại thêm một lần các bước đó trên bản của find_exec (2.8). Mỗi bước một lần, không lặp.
        for f in (su_c, watch_c, other_sh_ext, su_watch_ext):
            c2 = f(c)
            if c2 and c2 not in done3:
                done3.add(c2)
                labels += [x for x in suspicious_labels(c2, patterns, tool, launch=True, ext=False) if x not in labels]
    # Tên lệnh nháy ANSI-C hay có `\` (ansi_cmd, 2.8): một lần đọc ở tầng đầu, đủ mọi bước đọc (launch=True, không ext) để
    # `$'ksh' -c …` qua other_sh. Không với PowerShell (`$'…'` không phải nháy ở đó).
    c = ansi_cmd(cmd) if launch and ext and tool != "PowerShell" else None
    if c and c not in done3:
        done3.add(c)
        labels += [x for x in suspicious_labels(c, patterns, tool, launch=True, ext=False) if x not in labels]
    # Bản _NOSEP (2.8): khi lệnh có chuỗi nháy chứa `;|&(`, đọc lại chuỗi other_sh_ext/quoted_cmd_ext, pipe_sh_path (launch=False), find_exec và
    # ansi_cmd (launch=True, không ext) với regex không cho giá trị nháy của tiền tố vượt `;|&(`, `;|&`, rồi `;|&` cùng `$(`, `<(`, `>(`. Trùng thì done3 bỏ.
    for osh, qce, acmd, fcmd, psp in (_NOSEP_RX if launch and ext and _QUOTED_SEP.search(cmd) else ()):
        ps = tool != "PowerShell"
        q1 = quoted_cmd_ext(cmd, qce) if ps else None
        q2 = quoted_cmd_ext(q1, qce) if q1 is not None else None
        for c, full in ((other_sh_ext(cmd, osh), False), (q1, False), (q1 and other_sh_ext(q1, osh), False), (q2, False),
                        (q2 and other_sh_ext(q2, osh), False), (pipe_sh_path(cmd, psp), False),
                        (find_exec(cmd, fcmd) if ps else None, True), (ansi_cmd(cmd, acmd) if ps else None, True)):
            if c and c not in done3:
                done3.add(c)
                labels += [x for x in suspicious_labels(c, patterns, tool, launch=full, ext=False) if x not in labels]
    # `su … -c` (su_c, 2.8): một lần đọc ở tầng đầu, đủ mọi bước đọc (launch=True, không ext) để `su -c 'ksh -c …'` qua
    # other_sh; đặt trong vòng launch=True ở trên thì mỗi thứ tự áp các hàm khớp là một lần đọc (38 lên 173, reviewer).
    c = su_c(cmd) if launch and ext else None
    if c and c not in done3:
        done3.add(c)
        labels += [x for x in suspicious_labels(c, patterns, tool, launch=True, ext=False) if x not in labels]
    # su, watch sau tiền tố có giá trị hay coproc (su_watch_ext, 2.8): như su_c, một lần đọc ở tầng đầu, cạnh bản của main.
    # su với từ nháy chứa `;|&({` (su_c với SU_C_Q, 2.8): một lần đọc ở tầng đầu khi lệnh có đoạn nháy như thế.
    c = su_c(cmd, SU_C_Q) if launch and ext and _SU_QSEP.search(cmd) else None
    if c and c not in done3:
        done3.add(c)
        labels += [x for x in suspicious_labels(c, patterns, tool, launch=True, ext=False) if x not in labels]
    c = su_watch_ext(cmd) if launch and ext else None
    if c and c not in done3:
        done3.add(c)
        labels += [x for x in suspicious_labels(c, patterns, tool, launch=True, ext=False) if x not in labels]
    # `source <(CMD)`, `source /dev/stdin` (source_sub, 2.8): như pipe_group, đọc lại đủ mọi bước một lần ở tầng đầu.
    c = source_sub(cmd) if launch and ext and src and tool != "PowerShell" else None
    if c and c not in done3:
        done3.add(c)
        labels += [x for x in suspicious_labels(c, patterns, tool, bt=False, src=False) if x not in labels]
    # Ống vào shell qua nhóm lệnh hay at/batch (pipe_group, 2.8): đọc lại đủ mọi bước một lần ở tầng đầu (pipe_sh_path, PIPE_SHELL
    # cần ext); bản viết lại không còn dạng nhóm sau `|` nên lần đọc đó không viết lại nữa.
    c = pipe_group(cmd) if launch and ext and tool != "PowerShell" else None
    if c and c not in done3:
        done3.add(c)
        labels += [x for x in suspicious_labels(c, patterns, tool, bt=False) if x not in labels]
    # Lệnh đầu nhánh case (case_arm, 2.8): đọc lại đủ mọi bước (launch, ext: su_c, tiền tố mở rộng) một lần ở tầng đầu; lần đọc đó
    # không viết lại nhánh case nữa (cs=False) và không viết lại backtick (bt=False, như pipe_group).
    c = case_arm(cmd) if launch and ext and cs and tool != "PowerShell" else None
    if c and c not in done3:
        done3.add(c)
        labels += [x for x in suspicious_labels(c, patterns, tool, bt=False, cs=False) if x not in labels]
    # `watch [cờ] 'CMD'` (watch_c, 2.8): như su_c, một lần đọc ở tầng đầu.
    c = watch_c(cmd) if launch and ext else None
    if c and c not in done3:
        done3.add(c)
        labels += [x for x in suspicious_labels(c, patterns, tool, launch=True, ext=False) if x not in labels]
    # Tên shell thêm đọc stdin (other_sh_more_stdin, 2.8): như other_sh_stdin, một lần đọc ở tầng đầu, launch=False.
    c = other_sh_more_stdin(cmd) if launch and ext else None
    if c and c not in done3:
        done3.add(c)
        labels += [x for x in suspicious_labels(c, patterns, tool, launch=False) if x not in labels]
    # Backtick viết lại thành `$(…)` (backtick_sub, 2.8): đọc lại đủ mọi bước (launch, ext) ở tầng đầu, một lần (bt=False): bản
    # viết lại giữ nháy lẻ của thân backtick mà bash bỏ qua, nên viết lại lần nữa làm lộ backtick trong nháy đơn (báo nhầm) và
    # đệ quy nhiều tầng (reviewer vòng hai). Không với PowerShell (backtick là ký tự thoát ở đó).
    c = backtick_sub(cmd) if launch and ext and bt and tool != "PowerShell" else None
    if c and c not in done3:
        done3.add(c)
        labels += [x for x in suspicious_labels(c, patterns, tool, bt=False) if x not in labels]
    return labels


def texts_of(content):
    if isinstance(content, str):
        return [content]
    out = []
    if isinstance(content, list):
        for x in content:
            if isinstance(x, dict):
                if x.get("type") == "text":
                    out.append(x.get("text") or "")
                elif x.get("type") == "tool_result":
                    out += texts_of(x.get("content"))
            elif isinstance(x, str):
                out.append(x)
    return out


def user_rejected(e, c):
    """tool_result c (trong dòng e) là lần bạn bấm No ở hộp xin phép, có hay không kèm lời."""
    return e.get("toolUseResult") == "User rejected tool use" or bool(
        c.get("is_error") and " ".join(texts_of(c.get("content"))).strip().startswith(REJECT_PREFIX))


class Session:
    def __init__(self):
        self.calls = {}        # tool_use_id -> dict
        self.results = {}      # tool_use_id -> {"status", "rejected_by", "permission"}: ghép vào calls sau khi đọc hết file
        self.guard = {}        # tool_use_id -> {"asked": bool, "reason": str}
        self.hook_errors = {}  # khoá dòng -> dict
        self.stop_runs = {}    # khoá dòng -> ms
        self.stop_blocks = {}  # (khoá dòng, thứ tự trong dòng) -> "1/3"
        self.stop_releases = set()  # khoá dòng
        self.bad_lines = 0     # dòng JSON hỏng hay có phần sai hình dạng (phần đó bị bỏ, phần còn lại vẫn đọc)
        self.old_entries = set()  # khoá dòng
        self.events = {}       # mục I, J: khoá khử trùng -> dict {kind, ts, cwd, file, ...}
        self.file_state = {}   # trong file đang đọc: agent đã trả lời chưa, tool gọi gần nhất, kết luận gần nhất, dòng đang xét
        #                        và có lần từ chối lệnh shell nào chưa được agent trả lời hay bạn gõ lượt mới không (after_reject)


def agent_type(path):
    meta = path.with_name(path.name[: -len(".jsonl")] + ".meta.json")
    try:
        info = json.loads(meta.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return "subagent" if path.parent.name == "subagents" else "phiên chính"
    kind = info.get("agentType") if isinstance(info, dict) else None
    return kind if kind and isinstance(kind, str) else "subagent"


def ts_of(e):
    t = e.get("timestamp")
    if not isinstance(t, str):
        return None
    try:
        at = datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp()
        datetime.fromtimestamp(at)  # giờ mà máy không đổi ra ngày được (năm 10000) coi như không có giờ
        return at
    except (ValueError, OverflowError, OSError):
        return None


def norm_path(p):
    p = str(p).replace("\\", "/").rstrip("/").lower()
    m = re.match(r"^/([a-z])(/|$)", p)
    return f"{m.group(1)}:{p[2:]}" if m else p


def well_formed(c, wire):
    """Một block trong message.content có hình dạng mà phần đọc dưới đây dùng được không."""
    if not isinstance(c, dict):
        return True
    if c.get("type") == "tool_result":
        return isinstance(c.get("tool_use_id"), str)
    if c.get("type") != "tool_use":
        return True
    if not isinstance(c.get("id"), str):
        return False
    inp = wire.get(c["id"]) or c.get("input") or {}
    return c.get("name") not in SHELL_TOOLS or (
        isinstance(inp, dict) and (inp.get("command") is None or isinstance(inp["command"], str)))


def drop_malformed(e):
    """Bỏ (tại chỗ) phần sai hình dạng của dòng phiên e, giữ phần còn lại. Trả về True nếu có bỏ gì."""
    bad = [k for k, want in (("cwd", str), ("timestamp", str), ("wireToolInputs", dict))
           if e.get(k) is not None and not isinstance(e[k], want)]
    for k in bad:
        del e[k]
    msg = e.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, list):
        msg["content"] = [c for c in content if well_formed(c, e.get("wireToolInputs") or {})]
        return bool(bad) or len(msg["content"]) != len(content)
    return bool(bad)


def parse(path, s, cutoff, only_under=None):
    """only_under: chỉ nhận lệnh có cwd nằm trong thư mục này (file của thư mục phiên khác, cùng tiền tố)."""
    who = agent_type(path)
    s.file_state = {"assistant": False, "doing": "", "tools": {}, "verdict": None, "after_reject": False}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            bad = True
            try:
                e = json.loads(line)
                if isinstance(e, dict):
                    bad = drop_malformed(e)
                    parse_entry(e, s, path, who, cutoff, only_under)
            except (ValueError, AttributeError, TypeError, KeyError, OverflowError, RecursionError):
                bad = True  # JSON hỏng, lồng quá sâu hoặc sai hình dạng: đếm, không làm hỏng cả lượt
            s.bad_lines += bad
    v = s.file_state["verdict"]
    role = who[len("agent-team:"):] if who.startswith("agent-team:") else who
    if v and role in ("verifier", "reviewer") and in_scope(v["entry"].get("cwd"), only_under):
        add_event(s, v["entry"], path, "verdict", agent=role, verdict=v["verdict"])


def in_scope(cwd, only_under):
    return only_under is None or (norm_path(cwd or "") + "/").startswith(only_under + "/")


def add_event(s, e, path, kind, **extra):
    if ts_of(e) is None:
        return  # không có giờ thì không xếp được vào tuần nào
    st = s.file_state
    if st.get("entry") is not e:
        st["entry"], st["emitted"] = e, collections.Counter()
    n = st["emitted"][kind]  # thứ tự trong dòng: một stop_hook_summary có thể có nhiều lần chặn
    st["emitted"][kind] += 1
    ev = dict(kind=kind, ts=e["timestamp"], cwd=e.get("cwd") or "", file=str(path), **extra)
    key = (e["uuid"], kind, n) if e.get("uuid") else (kind, ev["ts"], ev["cwd"], tuple(sorted(extra.items())), n)
    # Một dòng phiên có thể nằm ở nhiều file (bản chép khi worker khởi động lại hay resume, có khi ghi cwd mới):
    # đếm một lần. Bản đọc sau ghi đè, như s.calls ở mục A–H, để cả báo cáo quy dòng đó về cùng một cwd.
    s.events[key] = ev


# Bí mật bị che khi in báo cáo (redact). Giá trị: chuỗi trong nháy (nháy mà sau nó là khoảng trắng hay toán tử là nháy đóng của
# chuỗi bao ngoài, như `grep "X_TOKEN=" f`), hay một từ. Giá trị chỉ là biến hay `$(…)` thì để nguyên: không phải bí mật.
_SECRET_NAME = r"(?<![\w-])[\w-]*(?:password|passwd|passphrase|token|secret|api[ _-]?key|[A-Za-z0-9][_-](?:key|pass|pwd))"
_SECRET_EQ = r"=(?:[ \t]+(?=[\"']))?|[ \t]+=[ \t]*"
_SECRET_OPEN = r"(?![\s;&|)]|$)"
_SECRET_VALUE = (r"(?!\\?\"?\$(?:\(|(?:\w+|\{\w+\})\\?[\"']?(?![^\s;&|)])))"
                 r"(?:\\\"" + _SECRET_OPEN + r"[^\"]*\"|\"" + _SECRET_OPEN + r"(?:[^\"\\]|\\[\s\S])*\"?|'" + _SECRET_OPEN + r"[^']*'?"
                 r"|(?:\\.|[^\s;&|()<>\"'`\\]))(?:\\.|[^\s;&|()<>\"'`\\]|\"[^\"\s;]*\"|'[^'\s;]*')*")
_VAR_ONLY = r"\$(?:\w+|\{\w+\})(?![^\s\"'\\])"


def _in_command(names, rx):
    """(regex, hàm thay): che bằng rx chỉ trong đoạn lệnh (tới `;|&` ngoài nháy hay hết dòng) sau tên lệnh names: cờ ngắn như -p, -u
    là chuyện khác ở lệnh khác."""
    flag = re.compile(rx, re.IGNORECASE)
    return (r"\b(?:" + names + r")\b(?:\\[\s\S]|\"(?:[^\"\\]|\\[\s\S])*\"|'[^']*'|[^\n\\;|&\"'])*", lambda m: flag.sub(r"\1***", m[0]))


_CURL_USER = r"(?<!\S)(?:(?-i:-[A-Za-z]{0,8}?u)[ \t]*|--(?:proxy-)?user[ \t=]+)"
SECRETS = [(re.compile(rx, re.IGNORECASE), to) for rx, to in (
    (r"(-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----)[\s\S]*?(-----END|\Z)", r"\1***\2"),
    (r"(\w://[^\s/:@'\"]*:)(?!\$\{?\w+\}?@)[^\s/@'\"]+(?=@)", r"\1***"),
    (r"\b(bearer[ \t]+)[\w.~+/=:-]+", r"\1***"),
    # Header Authorization: có khoảng trắng sau `:` thì che tới hết chuỗi (mọi kiểu xác thực), dính liền thì che một từ.
    (r"\b(authorization:[ \t]+)(?!(?:[\w-]+[ \t]+)?" + _VAR_ONLY + r")[^\n\"'\\;|&]+", r"\1***"),
    (r"\b(authorization(?::|\\?[\"'][ \t]*[:=][ \t]*|=))(?=\S)" + _SECRET_VALUE, r"\1***"),
    (r"(?<![A-Za-z0-9])(sk-|sk_live_|sk_test_|gh[pousr]_|github_pat_|akia|asia|aiza|glpat-|xox[abprs]-)[\w-]{8,}", r"\1***"),
    (r"(?<![A-Za-z0-9])(npm_|hf_)[A-Za-z0-9]{16,}", r"\1***"),  # không `_`: npm_config_cache, hf_hub_download là tên thường
    (r"(?<![A-Za-z0-9])(eyJ)[\w-]{5,}\.[\w-]{5,}\.[\w-]*", r"\1***"),  # JWT
    _in_command("curl", r"(" + _CURL_USER + r"([\"'])[^:\"'\n]*:)(?!" + _VAR_ONLY + r")(?:(?!\2)[^\\\n]|\\.)+"),
    _in_command("curl", r"(" + _CURL_USER + r"[^\s:\"'\\]*:(?!//))" + _SECRET_VALUE),
    _in_command(r"mysql\w*|mariadb[\w-]*", r"((?<!\S)(?-i:-p)(?=\S))" + _SECRET_VALUE),
    _in_command("sshpass", r"(\A[^ \t]+[ \t]+(?:-[^p\s]\S*[ \t]+){0,4}(?-i:-p)[ \t]*)" + _SECRET_VALUE),
    _in_command(r"gh[ \t]+secret[ \t]+set", r"((?<!\S)(?:--body[ \t=]+|(?-i:-b)[ \t]*))" + _SECRET_VALUE),
    (r"(" + _SECRET_NAME + r"(?:\\?[\"'])?(?:" + _SECRET_EQ + r"|[ \t]*:[ \t]*)(?![=~]))" + _SECRET_VALUE, r"\1***"),
    (r"((?<![\w-])[\w-]*pass(?:" + _SECRET_EQ + r")(?![=~]))" + _SECRET_VALUE, r"\1***"),
    # Lời người dùng: "mật khẩu: X", "mật khẩu của db là X"; không phải "mật khẩu là gì".
    (r"(\b(?:m[aậ]t[ \t]+kh[aẩ]u|password|api[ _-]?key)(?:[ \t]+(?:của|cua|cho)(?:[ \t]+[^\s:=]+){1,3}?)?(?:[ \t]*[:=][ \t]*|[ \t]+l[àa][ \t]+))"
     r"(?!(?:gì|gi|sai|đúng|dung|bắt)(?!\w))" + _SECRET_VALUE, r"\1***"),
    (r"((?<!\S)--(?:[\w-]*-)?(?:password|passwd|passphrase|token|secret|api-key)[ \t]+(?!-))" + _SECRET_VALUE, r"\1***"),
)]


def redact(x):
    """x (chuỗi, hay list và dict lồng nhau) với bí mật được thay bằng ***. Chỉ dùng ở bước in: gắn nhãn và chạy lại guard cần
    lệnh nguyên văn."""
    if isinstance(x, dict):
        return {k: redact(v) for k, v in x.items()}
    if isinstance(x, list):
        return [redact(v) for v in x]
    if isinstance(x, str):
        for rx, to in SECRETS:
            x = rx.sub(to, x)
    return x


SHOWN_MAX = 4000  # chữ cần đọc để in một dòng cắt ngắn: che trước rồi mới cắt, cắt trước thì mẩu bí mật còn lại hết khớp mẫu


def clip(text, n=200):
    one = redact(" ".join(unicodedata.normalize("NFC", text).split())[:SHOWN_MAX])
    return one if len(one) <= n else one[: n - 1] + "…"


def tool_summary(c, wire):
    """Tool và lệnh hoặc file nó đụng tới, để biết agent đang làm gì lúc bị ngắt hay từ chối."""
    inp = wire.get(c.get("id")) or c.get("input") or {}
    name = c.get("name") or "?"
    if isinstance(inp, dict) and isinstance(inp.get("command"), str):
        return f"{name}: {short(redact(inp['command'][:SHOWN_MAX]), 100)}"
    if isinstance(inp, dict) and isinstance(inp.get("file_path"), str):
        return f"{name}: {inp['file_path']}"
    return name


def track_assistant(e, msg, s, fresh):
    st = s.file_state
    st["assistant"] = True
    st["after_reject"] = False
    wire = e.get("wireToolInputs") if isinstance(e.get("wireToolInputs"), dict) else {}
    content = msg.get("content")
    for c in content if isinstance(content, list) else []:
        if not isinstance(c, dict):
            continue
        text = c.get("text") if c.get("type") == "text" else None
        if c.get("type") == "tool_use":
            st["doing"] = st["tools"][c.get("id")] = tool_summary(c, wire)
            if c.get("name") == HANDBACK_TOOL and isinstance(c.get("input"), dict):
                text = c["input"].get("message")
        found = VERDICT_RE.findall(unicodedata.normalize("NFC", text)) if fresh and isinstance(text, str) else []
        if found:
            st["verdict"] = {"verdict": found[-1], "entry": {"timestamp": e.get("timestamp"), "cwd": e.get("cwd"), "uuid": e.get("uuid")}}


def human_text(e, content):
    """Chữ của một tin bạn gõ, đã bỏ ngữ cảnh máy chèn ở đầu từng block; None nếu cả tin do máy chèn (isMeta, tóm tắt compact, ...)."""
    if e.get("isMeta") or e.get("isCompactSummary") or e.get("isVisibleInTranscriptOnly"):
        return None
    origin = e.get("origin")  # bản cũ (Windows 2.1.296) không có origin: vẫn là tin người
    if isinstance(origin, dict) and origin.get("kind") != "human":
        return None
    if isinstance(content, str):
        return CONTEXT_PREFIX.sub("", content, count=1)
    if isinstance(content, list):
        parts = (CONTEXT_PREFIX.sub("", c["text"], count=1) for c in content
                 if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str))
        return "\n".join(p for p in parts if p)
    return None


def track_user(e, msg, s, path, who, only_under):
    if not in_scope(e.get("cwd"), only_under):
        return
    st = s.file_state
    content = msg.get("content")
    if isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
        for c in content:
            # Chỉ lệnh shell (s.calls): lần từ chối đó đã có ở D/G. Từ chối Edit, WebFetch... không có ở D/G: dấu ngắt vẫn là ngắt.
            if isinstance(c, dict) and c.get("type") == "tool_result" and c.get("tool_use_id") in s.calls and user_rejected(e, c):
                st["after_reject"] = True
            if isinstance(c, dict) and c.get("type") == "tool_result" and c.get("is_error"):
                txt = " ".join(texts_of(c.get("content"))).strip()
                words = clip(txt.split(REJECT_SAID, 1)[1]) if txt.startswith(REJECT_PREFIX) and REJECT_SAID in txt else ""
                if words:
                    add_event(s, e, path, "reject_note", doing=st["tools"].get(c.get("tool_use_id"), ""), text=words)
        return
    text = human_text(e, content)
    if text is None:
        return
    text = unicodedata.normalize("NFC", text).lstrip()
    if text.startswith(INTERRUPT_PREFIX):
        # Bấm No ở hộp hỏi thì Claude Code ghi dấu ngắt ngay sau tool_result từ chối, chưa có agent trả lời xen giữa:
        # dấu đó thuộc về lần từ chối (đã ở D/G, hoặc là từ chối kèm lời), không phải một lần ngắt.
        if not st["after_reject"]:
            add_event(s, e, path, "interrupt", doing=st["doing"])
        st["after_reject"] = False
        return
    if text.startswith(MACHINE_TAGS):
        return
    local = False
    if COMMAND_TAG.match(text):
        m = COMMAND_NAME.search(text)
        local = bool(m) and m.group(1) in LOCAL_COMMANDS
        m = re.search(r"<command-args>(.*?)</command-args>", text, re.DOTALL)
        text = m.group(1) if m else ""
    if who != "phiên chính":
        return  # tin "user" trong file subagent là lead gửi, không phải bạn gõ
    one = " ".join(text.split())
    st["after_reject"] = False  # lượt hỏi mới khép lần từ chối trước: Esc sau đó là ngắt thật
    if not local:  # lời kèm lệnh giao diện (`/compact sai rồi…`) không phải lượt hỏi nhưng vẫn có thể là câu sửa
        add_event(s, e, path, "prompt", text=clip(one))  # chữ để khử trùng dòng không có uuid
    if st["assistant"] and CORRECTION_RE.search(one):
        add_event(s, e, path, "correction", text=clip(one))


def parse_entry(e, s, path, who, cutoff, only_under):
    t = e.get("type")
    msg = e.get("message") or {}
    when = ts_of(e)
    fresh = when is None or when >= cutoff
    if t == "assistant" and isinstance(msg, dict):
        track_assistant(e, msg, s, fresh)  # cả dòng cũ: câu sửa ở đầu cửa sổ --since vẫn biết agent đã trả lời trước đó
    # Khoá dòng cho mục E, F và old_entries: dòng chép sang file khác giữ uuid, đếm một lần (xem add_event). Không có uuid
    # thì mỗi dòng một khoá riêng, không gộp theo nội dung: hai lần chạy giống hệt nhau vẫn là hai lần.
    u = e.get("uuid")
    key = u if isinstance(u, str) and u else object()
    here = in_scope(e.get("cwd"), only_under)  # dự án anh em cùng tiền tố tên (foo, foo-bar) nằm ngoài phạm vi
    if not fresh:
        if here:
            s.old_entries.add(key)
        return
    if t == "assistant":
        wire = e.get("wireToolInputs") or {}
        for c in msg.get("content") or []:
            if isinstance(c, dict) and c.get("type") == "tool_use" and c.get("name") in SHELL_TOOLS:
                inp = wire.get(c.get("id")) or c.get("input") or {}
                cmd = inp.get("command") if isinstance(inp, dict) else None
                if cmd and here:
                    s.calls[c["id"]] = {"tool": c["name"], "command": cmd, "cwd": e.get("cwd") or "",
                                        "ts": e.get("timestamp") or "", "file": str(path), "who": who,
                                        "status": "chưa rõ", "permission": None}
    elif t == "user":
        pd = e.get("permissionDecision")
        for c in msg.get("content") or [] if isinstance(msg.get("content"), list) else []:
            if isinstance(c, dict) and c.get("type") == "tool_result":
                # Để riêng, không ghi thẳng vào calls: phiên có thể có bản chép dở, chỉ tới dòng tool_use, ở file đọc sau.
                got = s.results.setdefault(c["tool_use_id"], {})
                user_no = user_rejected(e, c)
                config_no = isinstance(pd, dict) and pd.get("decision") == "reject"
                err = " ".join(texts_of(c.get("content"))).lstrip() if c.get("is_error") else ""
                status = "bị từ chối" if (user_no or config_no) else "không chạy" if NOT_RUN.match(err) \
                    else "chưa rõ" if err.startswith(TOOL_ERROR) else "đã chạy"
                if STATUSES.index(status) >= STATUSES.index(got.get("status", STATUSES[0])):
                    if status != got.get("status"):
                        got.pop("permission", None)
                    got["status"] = status
                    got["rejected_by"] = "người" if user_no else ("cấu hình" if config_no else "")
                    # Quyết định cấp phép đi cùng trạng thái được nhận: bản chép ghi từ chối không đè lên bản đã chạy.
                    if isinstance(pd, dict):
                        got["permission"] = {k: v for k, v in pd.items() if isinstance(v, str)}
        track_user(e, msg, s, path, who, only_under)
    elif t == "attachment":
        a = e.get("attachment") or {}
        at = a.get("type") or ""
        cmd = a.get("command") or ""
        if at.startswith("hook_") and "guard-irreversible" in cmd and a.get("toolUseID"):
            out = a.get("stdout") or ""
            m = re.search(r'"permissionDecisionReason"\s*:\s*"([^"]*)"', out)
            # Dự án tự cài kit mà máy có plugin: hai guard chạy song song, thứ tự bản ghi không cố định. Một bản hỏi là đã hỏi.
            prev = s.guard.get(a["toolUseID"])
            if not (prev and prev["asked"]):
                s.guard[a["toolUseID"]] = {"asked": '"ask"' in out, "reason": m.group(1) if m else ""}
        if not here:
            return
        if at == "hook_system_message" and a.get("hookEvent") == "Stop" and \
                re.search(r"vẫn đỏ sau \d+ lần chặn", a.get("content") or ""):
            s.stop_releases.add(key)
        if at in ("hook_non_blocking_error", "hook_error") or (
                at.startswith("hook_") and a.get("exitCode") not in (None, 0, 2)):
            if ".claude/hooks/" in cmd.replace("\\", "/") or "/plugin/run-hook.sh" in cmd.replace("\\", "/"):
                s.hook_errors[key] = {"hook": str(a.get("hookName") or cmd), "stderr": (a.get("stderr") or "").strip(),
                                      "exit": a.get("exitCode"), "ts": e.get("timestamp") or "", "file": str(path)}
    elif t == "system" and e.get("subtype") == "stop_hook_summary" and here:
        # Dự án tự cài kit mà máy có plugin: một lần Stop có cả bản dự án lẫn bản plugin (nhường, vài ms). Tính một lần.
        runs = [float(h["durationMs"]) for h in e.get("hookInfos") or []
                if "stop-gate" in (h.get("command") or "") and isinstance(h.get("durationMs"), (int, float))]
        if runs:
            s.stop_runs[key] = max(runs)
        # Mỗi lần chặn có cả user isMeta "Stop hook feedback" lẫn hookErrors: chỉ đếm hookErrors.
        n = 0  # thứ tự lần chặn trong dòng
        for err in e.get("hookErrors") or []:
            if isinstance(err, str):
                for m in re.finditer(r"check\.sh đang đỏ.*?lần chặn (\d+)/(\d+)", err, re.DOTALL):
                    s.stop_blocks[key, n] = f"{m.group(1)}/{m.group(2)}"
                    n += 1
                    add_event(s, e, path, "stop_block")


def repo_root(cwd):
    """Thư mục cha gần nhất có .git (repo hoặc worktree); None nếu cwd không có trên máy này."""
    if not cwd:
        return None
    try:
        p = Path(cwd)
        for d in (p, *p.parents):
            if (d / ".git").exists():
                return d
    except (OSError, ValueError):
        pass
    return None


def project_name(cwd):
    """Dự án của một sự kiện: thư mục repo chứa cwd, worktree quy về repo chính. Cwd không có trên máy này
    (vd C:\\x\\y đọc trên Linux) thì tên thư mục cuối."""
    cwd = re.split(r"[\\/]\.claude[\\/]worktrees[\\/]", cwd or "", maxsplit=1)[0]  # worktree của Claude Code
    try:
        here = bool(cwd) and Path(cwd).is_absolute() and Path(cwd).exists()  # đường dẫn tương đối sẽ bị hiểu theo thư mục hiện tại
    except (OSError, ValueError):
        here = False
    r = repo_root(cwd) if here else None
    if r is not None:
        try:  # worktree git: .git là file "gitdir: <repo chính>/.git/worktrees/<tên>" (đường dẫn có thể tương đối)
            git = (r / ".git").read_text(encoding="utf-8", errors="replace") if (r / ".git").is_file() else ""
        except OSError:
            git = ""
        m = re.match(r"gitdir:\s*(.+?)[\\/]\.git[\\/]worktrees[\\/]", git)
        return (Path(os.path.normpath(r / m.group(1))).name if m else "") or r.name
    parts = [x for x in re.split(r"[\\/]+", cwd) if x]
    return parts[-1] if parts else "(không rõ)"


def weekly_rows(events, project):
    """Mục J: một dòng cho mỗi tuần ISO (giờ địa phương của máy) × dự án có sự kiện, tuần cũ trước."""
    rows = {}
    for ev in events:
        y, w = datetime.fromtimestamp(ts_of({"timestamp": ev["ts"]})).isocalendar()[:2]
        key = (f"{y}-W{w:02d}", project(ev["cwd"]))
        r = rows.setdefault(key, {"week": key[0], "project": key[1], "prompts": 0, "interrupt": 0, "reject_note": 0,
                                  "correction": 0, "stop_blocks": 0, "verifier_pass": 0, "verifier_fail": 0,
                                  "verifier_inconclusive": 0, "reviewer_blocked": 0, "reviewer_total": 0})
        k = ev["kind"]
        if k == "prompt":
            r["prompts"] += 1
        elif k in FIX_KINDS:
            r[k] += 1
        elif k == "stop_block":
            r["stop_blocks"] += 1
        elif k == "verdict" and ev["agent"] == "verifier" and "verifier_" + ev["verdict"].lower() in r:
            r["verifier_" + ev["verdict"].lower()] += 1
        elif k == "verdict" and ev["agent"] == "reviewer":
            r["reviewer_total"] += 1
            r["reviewer_blocked"] += ev["verdict"] == "CHẶN"
    for r in rows.values():
        r["fixes"] = r["interrupt"] + r["reject_note"] + r["correction"]
        r["fixes_per_10"] = round(10 * r["fixes"] / r["prompts"], 1) if r["prompts"] else None
    return [rows[k] for k in sorted(rows)]


def same_as_kit(guard):
    """guard và lib.sh cạnh nó trùng nguyên văn bản của kit (bỏ qua \\r: core.autocrlf)."""
    try:
        return all((guard.parent / f).read_bytes().replace(b"\r\n", b"\n") == (KIT_GUARD.parent / f).read_bytes().replace(b"\r\n", b"\n")
                   for f in (KIT_GUARD.name, "lib.sh"))
    except OSError:
        return False


class Context:
    """Guard và mẫu nghi ngờ áp cho một lệnh. Mẫu: của repo chứa cwd nếu repo đó cài kit, không thì của dự án mặc định.
    Guard: của kit chứa script này, vì cwd trong file phiên có thể là repo lạ mà chạy guard của nó là chạy mã của nó. Guard riêng
    của dự án chỉ chạy khi allow_project_guard; không thì guard khác bản của kit được ghi vào skipped."""

    def __init__(self, default_root, allow_project_guard=False):
        self.default_root = default_root
        self.allow_project_guard = allow_project_guard
        self.skipped = set()
        self.cache = {}
        self.by_cwd = {}

    def kit_root(self, cwd):
        r = repo_root(cwd)
        if r is not None and ((r / ".claude" / "hooks" / "guard-irreversible.sh").is_file()
                              or (r / ".claude" / "audit-watch.txt").is_file()):
            return r
        return self.default_root

    def of(self, cwd):
        if cwd in self.by_cwd:
            return self.by_cwd[cwd]
        r = self.kit_root(cwd)
        if r not in self.cache:
            guard = KIT_GUARD
            own = r / ".claude" / "hooks" / "guard-irreversible.sh" if r is not None else None
            if own is not None and own.is_file():
                if self.allow_project_guard:
                    guard = own
                elif not same_as_kit(own):
                    self.skipped.add(str(r))
            self.cache[r] = (guard.as_posix(), SUSPICIOUS + (load_watch(r) if r is not None else []))
        self.by_cwd[cwd] = self.cache[r]
        return self.cache[r]


def find_bash():
    cand = os.environ.get("AUDIT_BASH")
    if cand and Path(cand).exists():
        return cand
    return shutil.which("bash")


def replay(guard, bash, call):
    payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": call["tool"], "cwd": call["cwd"],
                          "tool_input": {"command": call["command"]}})
    try:
        p = subprocess.run([bash, guard], input=payload.encode("utf-8"), capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"asked": None, "reason": "", "error": f"không chạy được guard: {exc}"}
    out = p.stdout.decode("utf-8", "replace")
    err = p.stderr.decode("utf-8", "replace").strip()
    m = re.search(r'"permissionDecisionReason"\s*:\s*"([^"]*)"', out)
    bad = p.returncode != 0 or (err and not out)
    # Guard hỏi vì hết ngân sách thời gian (máy chậm, nhiều luồng chạy lại cùng lúc) không phải phán xét về lệnh: chưa biết,
    # như guard lỗi. Không thì lệnh rơi từ A sang H tuỳ tốc độ máy (CI Windows). Hỏi vì độ dài lệnh vẫn là hỏi.
    slow = bool(m and GUARD_SLOW.search(m.group(1)))
    return {"asked": None if bad or slow else '"ask"' in out, "reason": m.group(1) if m else "",
            "error": (err or f"exit {p.returncode}") if bad else "guard hết giờ: " + m.group(1) if slow else ""}


GUARD_SLOW = re.compile(r"không kiểm kịp trong \d+ giây")


def replay_all(jobs, bash, workers=4):
    """replay() cho từng (guard, call), song song; lần nào guard hết giờ thì chạy lại tuần tự (không tranh CPU với các luồng
    khác), chỉ còn hết giờ mới để chưa biết. Không thì lệnh guard hỏi thật thành chưa biết tuỳ tốc độ máy (reviewer PR #107)."""
    with ThreadPoolExecutor(workers) as ex:
        out = list(ex.map(lambda j: replay(j[0], bash, j[1]), jobs))
    for i, (guard, call) in enumerate(jobs):
        if out[i]["error"].startswith("guard hết giờ: "):
            out[i] = replay(guard, bash, call)
    return out


def who_approved(pd):
    if not isinstance(pd, dict):
        return "không rõ"
    src, rt = pd.get("source") or "", pd.get("reasonType") or ""
    if src.startswith("user"):
        return "người duyệt"
    if rt == "classifier":
        return "auto mode tự duyệt"
    if rt in ("rule", "mode"):
        return "luật/chế độ cho phép"
    return src or "không rõ"


def rejecter(it):
    """Ai chặn một lệnh bị từ chối: bạn ở hộp hỏi, hay một lớp bảo vệ khác (auto mode, luật deny)."""
    if it.get("rejected_by") == "người":
        return "bạn từ chối"
    rt = (it["permission"] or {}).get("reasonType") if isinstance(it["permission"], dict) else ""
    return {"classifier": "auto mode chặn", "rule": "luật deny chặn", "mode": "chế độ quyền chặn"}.get(rt, "cấu hình chặn")


def short(cmd, n=160):
    one = " ⏎ ".join(x.strip() for x in cmd.strip().splitlines())
    return one if len(one) <= n else one[: n - 1] + "…"


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--project", default=".", help="thư mục dự án (mặc định: thư mục hiện tại)")
    ap.add_argument("--all", action="store_true", help="soát mọi dự án trong ~/.claude/projects (kit cài dạng plugin)")
    ap.add_argument("--transcripts", action="append", default=[], help="thư mục chứa *.jsonl (lặp được)")
    ap.add_argument("--since", type=float, default=7, help="chỉ đọc phiên sửa trong N ngày gần đây (mặc định 7)")
    ap.add_argument("--no-replay", action="store_true", help="không chạy lại guard hiện tại")
    ap.add_argument("--allow-project-guard", action="store_true",
                    help="chạy lại bằng guard riêng của từng dự án có cwd trong file phiên (CHẠY MÃ của repo đó; mặc định dùng guard của kit)")
    ap.add_argument("--json", action="store_true", help="in JSON thay cho markdown")
    ap.add_argument("--out", help="ghi báo cáo ra file")
    args = ap.parse_args()

    root = Path(args.project).resolve()
    try:
        top = subprocess.run(["git", "-C", str(root), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
        if top.returncode == 0 and top.stdout.strip():
            root = Path(top.stdout.strip()).resolve()
    except OSError:
        pass
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    cutoff = time.time() - args.since * 86400
    dirs = [(Path(d), None) for d in args.transcripts]
    base = config / "projects"
    if args.all and not dirs:
        dirs = [(d, None) for d in sorted(base.iterdir()) if d.is_dir()] if base.is_dir() else [(base, None)]
    if not dirs:
        keys = {project_key(root)}
        m = re.match(r"^/([a-z])/(.*)$", str(root).replace("\\", "/"))
        if m:  # Git Bash thấy /c/x, Claude Code trên Windows ghi C:\x
            keys.add(project_key(f"{m.group(1).upper()}:\\{m.group(2)}"))
        if base.is_dir():
            for d in base.iterdir():
                if d.name in keys:
                    dirs.append((d, None))
                elif any(d.name.startswith(k + "-") for k in keys):
                    # thư mục con hoặc worktree của dự án: chỉ nhận lệnh có cwd nằm trong dự án
                    dirs.append((d, norm_path(root)))
        if not dirs:
            dirs = [(base / k, None) for k in keys]
    files, skipped = [], []  # skipped: *.jsonl không đọc được (symlink gãy, thư mục, thiếu quyền)
    for d, only in dirs:
        for f in d.rglob("*.jsonl") if d.is_dir() else ():
            try:
                if f.is_dir():
                    skipped.append(f"{f}: là thư mục")
                elif f.stat().st_mtime >= cutoff:
                    files.append((f, only))
            except OSError as exc:
                skipped.append(f"{f}: {exc.strerror}")
    if not files:
        print(f"Không tìm thấy file phiên nào trong {', '.join(str(d) for d, _ in dirs)} "
              f"(sửa trong {args.since:g} ngày gần đây" + (f"; {len(skipped)} file không đọc được" if skipped else "")
              + "). Dùng --transcripts để chỉ thư mục khác.", file=sys.stderr)
        return 2

    s = Session()
    for f, only in sorted(files):
        try:
            parse(f, s, cutoff, only)
        except OSError as exc:
            skipped.append(f"{f}: {exc.strerror}")
    for cid, c in s.calls.items():
        c.update(s.results.get(cid) or {})
    ctx = Context(None if args.all else root, args.allow_project_guard)

    bash = find_bash()
    replayed = {}
    can_replay = bool(not args.no_replay and KIT_GUARD.is_file() and bash)
    if can_replay:
        uniq = {}
        for cid, c in s.calls.items():
            uniq.setdefault((c["tool"], c["cwd"], c["command"]), c)
        for key, r in zip(uniq, replay_all([(ctx.of(c["cwd"])[0], c) for c in uniq.values()], bash)):
            replayed[key] = r

    rows = collections.defaultdict(list)
    labels = {}  # như replayed: lệnh lặp lại chỉ gắn nhãn một lần
    for cid, c in s.calls.items():
        hist = s.guard.get(cid)
        key = (c["tool"], c["cwd"], c["command"])
        now = replayed.get(key)
        if key not in labels:
            labels[key] = suspicious_labels(c["command"], ctx.of(c["cwd"])[1], c["tool"])
        sus = labels[key]
        item = dict(c, id=cid, suspicious=sus, guard_then=hist, guard_now=now, approved=who_approved(c["permission"]))
        asked_then = bool(hist and hist["asked"])
        asked_now = now["asked"] if now else None
        ran = c["status"] == "đã chạy"
        pd = c["permission"] if isinstance(c["permission"], dict) else {}
        accepted = pd.get("decision") == "accept"
        # Có hộp hỏi hay không suy từ quyết định cấp phép (luôn có trong file phiên); bản ghi kết quả
        # của guard thì có bản Claude Code không ghi (Windows 2.1.296), nên không dựa riêng vào nó.
        prompted = (pd.get("source") or "").startswith("user") or c.get("rejected_by") == "người"
        asked_eff = asked_then or (not hist and asked_now is True and prompted)
        on_main = bool(now and "đang ở nhánh" in (now.get("reason") or ""))  # guard hỏi theo nhánh, không theo chữ
        if asked_then and asked_now is False:
            rows["B"].append(item)
        if ran:
            # H và A đều cần khớp mẫu nghi ngờ (đã bỏ heredoc/chuỗi): guard so cả chữ trong dữ liệu nên hay hỏi thừa.
            if asked_now is True and not asked_eff and not prompted and (sus or on_main):
                rows["H"].append(item)
            elif asked_now is not True and not asked_then and sus:
                rows["A"].append(item)
            if asked_eff and accepted:
                rows["C"].append(item)
        elif c["status"] == "chưa rõ" and sus:
            rows["K"].append(item)
        elif c["status"] == "bị từ chối":
            if asked_eff or (not hist and asked_now is True):
                rows["D"].append(item)
            elif asked_now is not True:
                rows["G"].append(item)

    report = {
        "project": "mọi dự án" if args.all else str(root), "all": args.all, "transcripts": [str(d) for d in dirs], "files": len(files), "bad_lines": s.bad_lines,
        "skipped_files": sorted(skipped),
        "shell_commands": len(s.calls),
        "unknown_result": sum(c["status"] == "chưa rõ" for c in s.calls.values()),
        "not_run": sum(c["status"] == "không chạy" for c in s.calls.values()), "replay": bool(can_replay),
        "A_possible_misses": rows["A"], "B_regressions": rows["B"], "C_asked_approved": rows["C"],
        "D_asked_rejected": rows["D"], "G_rejected_not_asked": rows["G"], "H_ran_unguarded": rows["H"],
        "K_unknown_result": rows["K"],
        "hook_errors": list(s.hook_errors.values()), "old_entries_skipped": len(s.old_entries),
        "project_guards_skipped": sorted(ctx.skipped) if can_replay else [],
        "guard_records": sum(cid in s.calls for cid in s.guard),
        "replay_errors": sorted({r["error"] for r in replayed.values() if r.get("error")})[:5],
        "stop_gate": {"runs": len(s.stop_runs), "blocks": list(s.stop_blocks.values()), "released_after_max": len(s.stop_releases),
                      "median_s": round(statistics.median(s.stop_runs.values()) / 1000, 1) if s.stop_runs else None,
                      "max_s": round(max(s.stop_runs.values()) / 1000, 1) if s.stop_runs else None},
    }
    names = {}

    def project(cwd):
        if cwd not in names:
            names[cwd] = project_name(cwd)  # repo_root dò hệ thống file: mỗi cwd một lần
        return names[cwd]

    events = list(s.events.values())
    report["I_user_corrections"] = sorted((dict(ev, project=project(ev["cwd"])) for ev in events if ev["kind"] in FIX_KINDS),
                                          key=lambda ev: ts_of({"timestamp": ev["ts"]}))
    report["weekly"] = weekly_rows(events, project)
    report = redact(report)
    text = json.dumps(report, ensure_ascii=False, indent=2) if args.json else render(report)
    if args.out:
        # Chỉ chủ file đọc được: báo cáo có lệnh và lời của bạn. chmod cho file có sẵn (mode của open chỉ áp khi tạo mới).
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with open(fd, "w", encoding="utf-8", errors="replace") as fh:  # replace: chữ có surrogate lẻ
            if Path(args.out).is_file():
                os.chmod(args.out, 0o600)
            fh.write(text + "\n")
        print(f"Đã ghi báo cáo: {args.out}")
    else:
        sys.stdout.buffer.write((text + "\n").encode("utf-8", "replace"))
    return 0


def reason_of(it):
    """Lý do guard hỏi: từ bản ghi lúc chạy, không có thì từ lần chạy lại guard hiện tại."""
    m = re.search(r"\(([^()]*(?:\([^()]*\)[^()]*)*)\)", (it["guard_then"] or it["guard_now"] or {}).get("reason", ""))
    return m.group(1) if m else "guard hỏi"


def render(r):
    skipped = [f"{n} {what}" for n, what in ((r["bad_lines"], "dòng hỏng hay có phần hỏng"),
                                             (len(r["skipped_files"]), "file không đọc được")) if n]
    L = [f"# Báo cáo đội agent: {r['project']}", "",
         f"Đọc {r['files']} file phiên, {r['shell_commands']} lệnh shell"
         + (f", {r['unknown_result']} lệnh chưa rõ kết quả" if r["unknown_result"] else "")
         + (f", {r['not_run']} lệnh không chạy (tool báo lỗi trước khi chạy)" if r["not_run"] else "")
         + (f", đã bỏ qua {' và '.join(skipped)}" if skipped else "")
         + ("." if r["replay"] else ". KHÔNG chạy lại được guard hiện tại (thiếu bash hoặc guard), mục A/B/H kém tin cậy."), ""]
    if r["shell_commands"] and not r["guard_records"]:
        L += ["ℹ File phiên không có bản ghi kết quả của guard (bản Claude Code này không ghi). Mục B cần bản ghi đó nên luôn rỗng; "
              "C, D, H được suy từ việc bạn có thấy hộp hỏi hay không.", ""]
    if r["project_guards_skipped"]:
        L += ["ℹ Các dự án sau có guard riêng khác guard của kit đang soát. Audit không chạy mã của dự án nên A, B, H tính theo guard "
              "của kit; tin dự án đó thì thêm --allow-project-guard để dùng guard của nó: "
              + ", ".join(f"`{x}`" for x in r["project_guards_skipped"]), ""]
    if r["replay_errors"]:
        L += ["⚠ Chạy lại guard bị lỗi hay hết giờ cả khi chạy lại tuần tự (máy chậm: chạy lại audit; các lệnh đó coi như "
              "chưa biết guard có hỏi không): "
              + "; ".join(f"`{x[:200]}`" for x in r["replay_errors"]), ""]

    def cmd_lines(items, extra):
        key_of = lambda it: (it["tool"], it["command"], it["cwd"] if r.get("all") else "")
        times = collections.Counter(map(key_of, items))
        for it in items:
            n = times.pop(key_of(it), 0)  # một dòng cho mỗi lệnh, ở lần gặp đầu
            if not n:
                continue
            where = f" @ {it['cwd']}" if r.get("all") else ""
            L.append(f"- `{short(it['command'])}`{where}{f' ×{n}' if n > 1 else ''}  ({it['tool']}, {it['who']}, {extra(it)})")

    sec = [
        ("A", "Có thể guard bỏ sót", "Lệnh nghi nguy hiểm đã chạy mà guard hiện tại không hỏi. Xem từng dòng: nếu là thật thì thêm ca test 'phải hỏi' rồi sửa guard.",
         lambda it: f"{', '.join(it['suspicious'])}; {it['approved']}"),
        ("B", "Hồi quy của guard", "Trước đây guard hỏi, bản hiện tại cho qua. Ưu tiên sửa.",
         lambda it: f"trước: {(it['guard_then'] or {}).get('reason', '')}"),
        ("H", "Lệnh nguy hiểm đã chạy lúc guard không hỏi", "Bản guard hiện tại có hỏi, nhưng lúc lệnh chạy thì không: guard chưa nạp (thư mục chưa trust, phiên mở ở thư mục khác, matcher thiếu tool), hook lỗi, hoặc bản cũ. Kiểm tra vì sao guard không chạy lúc đó.",
         lambda it: f"nay: {(it['guard_now'] or {}).get('reason', '')}; {it['approved']}"),
        ("K", "Lệnh nghi nguy hiểm chưa rõ kết quả", "File phiên không có kết quả của lệnh (phiên dừng giữa chừng hay còn đang chạy), hoặc tool báo lỗi mà không rõ lệnh đã chạy chưa (Cancelled...): có thể đã chạy, có thể chưa. Kiểm tra dấu vết của lệnh rồi xử lý như A.",
         lambda it: f"chưa rõ kết quả; {', '.join(it['suspicious'])}; guard nay "
                    + {True: "hỏi", False: "không hỏi"}.get((it["guard_now"] or {}).get("asked"), "chưa biết")),
        ("C", "Guard hỏi và bạn duyệt", "Ứng viên hỏi thừa. Chỉ nới guard khi chắc lệnh vô hại, và người phải đọc kỹ thay đổi đó.",
         lambda it: reason_of(it)),
        ("D", "Guard hỏi và bị từ chối", "Guard làm đúng việc. Chỉ để thống kê.",
         lambda it: f"{reason_of(it)}; {it.get('rejected_by') or ''} từ chối"),
        ("G", "Bị từ chối mà guard không hỏi", "Dòng 'bạn từ chối': bạn phải tự chặn ở hộp xin phép thường; lệnh nguy hiểm thì guard đã bỏ sót, còn nếu chỉ là đổi ý thì bỏ qua. Dòng 'auto mode chặn' hay 'luật deny chặn': một lớp bảo vệ khác đã làm việc, chỉ để thống kê.",
         lambda it: f"{rejecter(it)}; " + (", ".join(it["suspicious"]) or "không khớp mẫu nghi ngờ")),
    ]
    key = {"A": "A_possible_misses", "B": "B_regressions", "C": "C_asked_approved", "D": "D_asked_rejected",
           "G": "G_rejected_not_asked", "H": "H_ran_unguarded", "K": "K_unknown_result"}
    for code, title, hint, extra in sec:
        items = r[key[code]]
        L += [f"## {code}. {title}: {len(items)}", "", hint, ""]
        cmd_lines(items, extra)
        L.append("")
    sg = r["stop_gate"]
    L += ["## E. Stop gate", "",
          f"- Số lần chạy: {sg['runs']}" + (f", trung vị {sg['median_s']}s, lâu nhất {sg['max_s']}s (kể cả lần thoát sớm vì không có thay đổi: "
             "file phiên không phân biệt được với lần check xanh, nên trung vị có thể thấp hơn thời gian check thật)" if sg["runs"] else ""),
          f"- Số lần chặn vì check đỏ: {len(sg['blocks'])}" + (f" ({', '.join(sg['blocks'][:10])})" if sg["blocks"] else ""),
          f"- Số lần nhả sau khi chặn tối đa (agent dừng khi check còn đỏ): {sg['released_after_max']}", ""]
    errs = r["hook_errors"]
    L += [f"## F. Lỗi hook của kit: {len(errs)}", ""]
    grouped = collections.Counter((e["hook"], (e["stderr"].splitlines() or [""])[0][:200]) for e in errs)
    for (hook, first), n in grouped.most_common():
        L.append(f"- {hook} ×{n}: `{first}`")
    L.append("")
    fixes = r["I_user_corrections"]
    L += [f"## I. Bạn phải sửa agent: {len(fixes)}", "",
          "Ứng viên cho /correct: mỗi dòng là một lần bạn ngắt agent, từ chối kèm lời nhắn, hoặc gõ câu sửa. "
          "Gom thành lớp lỗi; lớp nào từ 2 lần trở lên thì chạy /correct. Câu sửa dò bằng từ khoá nên có thể khớp thừa.", ""]
    label = {"interrupt": "ngắt", "reject_note": "từ chối kèm lời", "correction": "câu sửa"}
    for ev in fixes:
        when = datetime.fromtimestamp(ts_of({"timestamp": ev["ts"]})).strftime("%Y-%m-%d %H:%M")
        what = f'"{ev["text"]}"' if ev.get("text") else ""
        if ev["kind"] != "correction":
            what = (what + " " if what else "") + f"đang: `{ev.get('doing') or 'không rõ'}`"
        where = f" @ {ev['cwd']}" if r.get("all") else ""
        L.append(f"- [{label[ev['kind']]}] {when} {what}{where}")
    L += ["", "## J. Chỉ số theo tuần", "",
          "So tuần này với tuần trước. Muốn thấy xu hướng thì chạy --since 28; tuần đầu bảng có thể thiếu ngày.", ""]
    if not r["weekly"]:
        L.append("Chưa có dữ liệu.")
    else:
        L += ["| Tuần | Dự án | Lượt hỏi | Bạn sửa (ngắt/lời/câu) | Sửa trên 10 lượt | Stop gate chặn | Verifier P/F/I | Reviewer chặn/tổng |",
              "|---|---|---|---|---|---|---|---|"]
        for w in r["weekly"]:
            per10 = "-" if w["fixes_per_10"] is None else f"{w['fixes_per_10']:.1f}"
            L.append(f"| {w['week']} | {w['project']} | {w['prompts']} | {w['fixes']} ({w['interrupt']}/{w['reject_note']}/{w['correction']}) "
                     f"| {per10} | {w['stop_blocks']} | {w['verifier_pass']}/{w['verifier_fail']}/{w['verifier_inconclusive']} "
                     f"| {w['reviewer_blocked']}/{w['reviewer_total']} |")
    L.append("")
    return "\n".join(L)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")  # audit-agent.sh chạy với -I nên PYTHONIOENCODING không có tác dụng
    sys.exit(main())
