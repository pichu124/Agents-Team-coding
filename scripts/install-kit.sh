#!/usr/bin/env bash
# Cài bộ agent team vào một git repo khác.
#   ./scripts/install-kit.sh <repo-đích> [--force]
# - Chép agents, hooks, 4 skill của kit, scripts/{check,validate-kit,test-hooks,audit-agent,test-audit}.sh, audit-agent.py, guard-ask-floor.
# - Gộp permissions + hooks vào .claude/settings.json sẵn có (giữ nguyên các khoá khác).
# - Repo chưa có CLAUDE.md: tạo từ templates/project-CLAUDE.md. Đã có thì không đụng (CLAUDE.md còn quy ước
#   đội chép từ kit cũ thì cảnh báo).
# - Luôn tạo hoặc cập nhật .claude/rules/agent-team.md (quy ước đội). Cài lại chỉ thay phần của kit
#   (tới dòng <!-- agent-team:kit-end ... -->), giữ quy ước riêng dự án viết dưới dòng đó.
# - Ghi .claude/agent-team-kit.txt: commit kit đã cài và danh sách file của kit. Cài lại thì báo ⚠ file mà kit
#   đã bỏ nhưng repo vẫn còn (không tự xoá), báo tiếp ở mọi lần cài cho tới khi người dùng xoá.
# - Mục kit-pinned: của .claude/agent-team-kit.txt (người dùng sửa tay, mỗi dòng một đường file kit): file kit có tên ở
#   đó và đang có trong repo thì giữ nguyên, không cập nhật, không coi là trùng (kể cả với --force), không đụng index.
# - Thêm "*.sh text eol=lf" vào .gitattributes; thêm ngoại lệ .gitignore nếu kit bị ignore; ignore artifacts/.
# - File của kit mà repo đã có và khác bản kit hiện tại: trùng một bản đã commit trong lịch sử kit (dự án chưa
#   sửa; chỉ khác dòng kết thúc cũng tính là trùng) thì cập nhật luôn. Không trùng bản nào (dự án đã sửa, hoặc
#   file riêng trùng tên) thì dừng, không chép gì (trừ khi --force).
# - Đích không ghi được (symlink gãy, thư mục, không có quyền) thì dừng trước khi đụng repo. Lỗi ghi giữa chừng (đĩa
#   đầy) thì ✘, exit 1, file đang có còn nguyên: ghi ra file tạm cùng thư mục rồi mới thay.
# Chạy lại nhiều lần vẫn cho cùng kết quả.
set -uo pipefail

kit="$(cd "$(dirname "$0")/.." && pwd)"
target="${1:-}"
force="${2:-}"
if [ -z "$target" ] || [ ! -d "$target" ]; then
  echo "Cách dùng: $0 <repo-đích> [--force]" >&2
  exit 2
fi
target="$(cd "$target" && pwd)"
if ! git -C "$target" rev-parse --show-toplevel >/dev/null 2>&1; then
  echo "✘ $target không phải git repo" >&2
  exit 1
fi
pre="$(git -C "$target" rev-parse --show-prefix)" # "" khi đích là gốc repo, "a/b/" khi là thư mục con
if [ "$target" = "$kit" ]; then
  echo "✘ repo đích trùng với kit" >&2
  exit 1
fi

py=""
for c in python3 python py; do
  if "$c" -I -c 'import json' >/dev/null 2>&1; then
    py="$c"
    break
  fi
done

work="$(mktemp -d)" || { echo "✘ không tạo được thư mục tạm" >&2; exit 1; }
st_tmp=() # file tạm nằm cạnh đích, chờ thay vào st_dst
st_dst=()
cleanup() {
  [ "${#st_tmp[@]}" -gt 0 ] && rm -f "${st_tmp[@]}"
  rm -rf "$work"
}
trap cleanup EXIT

# resolve <đường>: đặt $real là đích thật khi đi theo symlink (thay file bằng mv thì phải thay đích, không thay symlink).
resolve() {
  local l n=0
  real="$1"
  while [ -L "$real" ] && [ "$n" -lt 40 ]; do
    l="$(readlink "$real")"
    case "$l" in /* | [A-Za-z]:*) real="$l" ;; *) real="${real%/*}/$l" ;; esac
    n=$((n + 1))
  done
}
# blocked <đường trong repo đích>: không ghi được thì in ✘ kèm lý do, trả về 0. Chỉ xem, không đụng gì. Nhiều file cùng
# vướng một thư mục thì chỉ in file đầu.
said=""
blocked() {
  local p="$target/$1" d="" why=""
  if [ -L "$p" ] && [ ! -e "$p" ]; then why="là symlink gãy"
  elif [ -d "$p" ]; then why="là thư mục"
  elif [ -e "$p" ] && [ ! -f "$p" ]; then why="không phải file thường"
  elif [ -e "$p" ] && [ ! -w "$p" ]; then why="không có quyền ghi"
  else
    resolve "$p"
    d="${real%/*}"
    while [ ! -e "${d:-/}" ] && [ ! -L "$d" ]; do d="${d%/*}"; done
    d="${d:-/}"
    if [ -L "$d" ] && [ ! -e "$d" ]; then why="nằm dưới $d là symlink gãy"
    elif [ ! -d "$d" ]; then why="nằm dưới $d không phải thư mục"
    elif [ ! -w "$d" ] || [ ! -x "$d" ]; then why="nằm trong $d không có quyền ghi"
    fi
  fi
  [ -n "$why" ] || return 1
  if [ -n "$d" ]; then
    [ "$d" != "$said" ] || return 0
    said="$d"
  fi
  echo "✘ không ghi được $1: $why" >&2
}
write_failed() { # write_failed <file>: dừng, file đang có của dự án chưa bị đụng tới
  echo "✘ không ghi được $1 (lỗi ở trên): đã dừng, file này giữ bản cũ. Sửa lỗi rồi chạy lại installer." >&2
  exit 1
}
# stage <nguồn> <đường trong repo đích>: ghi nội dung nguồn ra file tạm cạnh đích và kiểm lại. File đã có thì file tạm
# lấy quyền của nó. flush thay mọi đích đang chờ: đĩa đầy ở stage thì chưa đích nào đổi.
stage() {
  local t
  resolve "$target/$2"
  t="$real.kit-tmp.$$"
  [ -d "${real%/*}" ] || mkdir -p "${real%/*}" || write_failed "$2"
  st_tmp+=("$t")
  st_dst+=("$real")
  if [ -e "$real" ]; then
    cp -p "$real" "$t" && cat "$1" > "$t"
  else
    cp "$1" "$t"
  fi && cmp -s "$1" "$t" || write_failed "$2"
  case "$2" in *.sh) [ -x "$t" ] || chmod +x "$t" || write_failed "$2" ;; esac
}
flush() {
  local i=0
  while [ "$i" -lt "${#st_tmp[@]}" ]; do
    mv -f "${st_tmp[$i]}" "${st_dst[$i]}" || write_failed "${st_dst[$i]#"$target/"}"
    i=$((i + 1))
  done
  st_tmp=()
  st_dst=()
}
put() { stage "$1" "$2" && flush; }

files=()
while IFS= read -r f; do
  files+=("$f")
done < <(
  cd "$kit" && find .claude/agents .claude/hooks \
    .claude/skills/team-lead .claude/skills/create-verify-skill .claude/skills/correct .claude/skills/agent-audit \
    -type f | sort
  printf '%s\n' scripts/check.sh scripts/validate-kit.sh scripts/test-hooks.sh scripts/guard-ask-floor \
    scripts/audit-agent.sh scripts/audit-agent.py scripts/test-audit.sh
)

# Chỉ khi kit là gốc repo: kit giải nén vào trong một repo khác thì HEAD và lịch sử là của repo đó.
kit_repo=""
cdup="$(git -C "$kit" rev-parse --show-cdup 2>/dev/null)" && [ -z "$cdup" ] && kit_repo=1

# kit_had <f>: file <f> của repo đích trùng một bản đã commit của <f> trong lịch sử kit, kể cả bản chỉ merge commit
# mới có (-m: diff của merge với từng parent; thiếu nó thì git log --raw bỏ qua merge). log.diffMerges=separate đặt
# lại nghĩa của -m (config off hay remerge của người dùng đè nó: bỏ merge, hay thêm blob giả); --full-history không
# cắt lịch sử ở merge trùng một parent (lọc theo đường dẫn thì git chỉ đi theo parent đó; git 2.43 với -m đã không
# cắt, ca AMc chỉ đỏ khi config đè -m, nên không test nào giữ cờ này). Băm hai cách, cách nào
# trùng cũng được: qua filter eol của kit (--path; kit clone với core.autocrlf=true có file CRLF mà blob là LF) và
# byte thô (--no-filters; lịch sử có blob CRLF thì filter lại đổi file sang LF). Git lỗi thì coi như không trùng.
kit_had() {
  local blob hist opt
  [ -n "$kit_repo" ] || return 1
  hist="$(git -c log.diffMerges=separate -C "$kit" log --format= --raw --no-abbrev --no-renames -m --full-history \
    -- "$1" 2>/dev/null)" || return 1
  for opt in --path="$1" --no-filters; do
    blob="$(git -C "$kit" hash-object "$opt" -- "$target/$1" 2>/dev/null)" || continue
    case "$hist" in *" $blob "*) return 0 ;; esac
  done
  return 1
}

# Mục kit-pinned: của manifest (người dùng sửa tay): đọc trước khi so file, để file ghim không bị cập nhật hay tính là
# trùng. Chỉ đọc đường dẫn, không thực thi gì trong file. Dòng trống, dòng # và dòng lặp bỏ qua; CRLF đọc được.
manifest="$target/.claude/agent-team-kit.txt"
nl=$'\n'
cr=$'\r'
pinned=""
if [ -f "$manifest" ]; then
  in_pin=0
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%"$cr"}"
    hdr="${line%"${line##*[! 	]}"}" # bỏ dấu cách, tab cuối (gõ tay): cả tên mục lẫn dòng ghim
    case "$hdr" in
      kit-pinned:) in_pin=1; continue ;;
      kit-commit:* | kit-files: | kit-dropped:) in_pin=0; continue ;;
    esac
    case "$hdr" in
      '' | '#'*) ;;
      *)
        [ "$in_pin" = 1 ] || continue
        case "$nl$pinned" in *"$nl$hdr$nl"*) continue ;; esac
        pinned="$pinned$hdr$nl"
        ;;
    esac
  done < "$manifest"
fi
listed() { case "$nl$2$nl" in *"$nl$1$nl"*) return 0 ;; esac; return 1; } # listed <dòng> <danh sách mỗi dòng một mục>
kit_list="$(printf '%s\n' "${files[@]}")"
pin_kept=""   # file ghim đang có trong repo: không chép, không so, không đụng index (tên riêng: kept là biến báo CLAUDE.md)
for f in "${files[@]}"; do
  listed "$f" "$pinned" && [ -e "$target/$f" ] && pin_kept="$pin_kept$f$nl"
done

settings="$target/.claude/settings.json"
rules="$target/.claude/rules/agent-team.md"
attrs="$target/.gitattributes"
new_attrs=""
LC_ALL=C grep -qsxF '*.sh text eol=lf' "$attrs" || new_attrs=1

# .gitignore mới (ngoại lệ cho file kit bị ignore, và artifacts/): soạn và thử trong cây thư mục tạm chỉ có các file
# .gitignore của repo, nên luật nào chặn mà ngoại lệ không gỡ được thì biết trước khi chép. Dùng git dir thật: vẫn tính
# info/exclude, excludesFile của người dùng và file đã theo dõi.
sim="$work/tree"
sim_ignore="$sim/$pre.gitignore"
gitdir="$(git -C "$target" rev-parse --absolute-git-dir)"
top="$target/$(git -C "$target" rev-parse --show-cdup)"
mkdir -p "$sim/$pre" || write_failed .gitignore
sim_copy() { # sim_copy <thư mục thật>/ <thư mục trong cây tạm>/
  [ -f "$1.gitignore" ] || return 0
  mkdir -p "$2" && cat "$1.gitignore" > "$2.gitignore" || write_failed .gitignore
}
rel=""
rest="$pre"
while [ -n "$rest" ]; do
  sim_copy "$top$rel" "$sim/$rel"
  rel="$rel${rest%%/*}/"
  rest="${rest#*/}"
done
for d in "" .claude/ .claude/agents/ .claude/hooks/ .claude/skills/ .claude/skills/team-lead/ .claude/rules/ scripts/ \
  artifacts/ artifacts/verify/; do
  sim_copy "$target/$d" "$sim/$pre$d"
done
sim_ignored() { git -C "$sim" --git-dir="$gitdir" --work-tree=. check-ignore "$1" -- "$pre$2"; } # sim_ignored <-q|-v> <file>
ignore_msg=""
ignored=()
for probe in .claude/agents/architect.md .claude/hooks/stop-gate.sh .claude/skills/team-lead/SKILL.md \
             .claude/rules/agent-team.md .claude/settings.json .claude/agent-team-kit.txt scripts/check.sh; do
  [ -L "$target/${probe%%/*}" ] && continue # thư mục là symlink: git không theo dõi file bên trong, ngoại lệ vô nghĩa
  sim_ignored -q "$probe" && ignored+=("$probe")
done
if [ "${#ignored[@]}" -gt 0 ]; then
  {
    echo
    echo "# Bộ agent team (Agents-Team-coding)"
    # Git không bật lại được file nằm trong thư mục cha đã bị ignore, nên mở từ thư mục cấp cao nhất.
    # Chỉ ghi !dir/ (không ghi !dir/**): dạng ** đứng cuối file sẽ đè luật .env, *.log... phía trên.
    for p in "${ignored[@]}"; do
      case "$p" in
        .claude/settings.json | .claude/agent-team-kit.txt) echo "!$p" ;;
        .claude/*) d="${p#.claude/}"; printf '!.claude/%s/\n' "${d%%/*}" ;;
        *) printf '!%s/\n' "${p%%/*}" ;;
      esac
    done
  } >> "$sim_ignore" || write_failed .gitignore
  nstill=0
  for p in "${ignored[@]}"; do
    sim_ignored -q "$p" || continue
    nstill=$((nstill + 1))
    echo "✘ $p bị ignore, ngoại lệ !... không gỡ được: $(sim_ignored -v "$p" | cut -f 1)" >&2
  done
  if [ "$nstill" -gt 0 ]; then
    echo "✘ dừng: $nstill file của kit bị ignore, chưa đổi gì trong repo." >&2
    echo "  Sửa luật rồi chạy lại, vd đổi .claude/ thành .claude/* trong .gitignore." >&2
    exit 1
  fi
  ignore_msg="✔ .gitignore: thêm ngoại lệ cho ${ignored[*]}$nl"
fi
# Bằng chứng của verifier (artifacts/verify/<slug>/) không thuộc mã nguồn. Không ignore thì Stop gate
# coi là thay đổi và chạy check ở mọi lượt, và agent có thể lỡ commit nó.
if ! sim_ignored -q artifacts/verify/probe.txt; then
  {
    echo
    echo "# Bằng chứng của verifier (Agents-Team-coding)"
    echo "artifacts/"
  } >> "$sim_ignore" || write_failed .gitignore
  ignore_msg="${ignore_msg}✔ .gitignore: bỏ qua artifacts/ (bằng chứng của verifier)$nl"
fi

# Mọi đích sắp ghi, kiểm trước khi đụng repo.
nblocked=0
for f in "${files[@]}"; do
  listed "$f" "$pin_kept" && continue
  blocked "$f" && nblocked=$((nblocked + 1))
done
for f in .claude/settings.json .claude/rules/agent-team.md .claude/agent-team-kit.txt; do
  blocked "$f" && nblocked=$((nblocked + 1))
done
[ ! -f "$target/CLAUDE.md" ] && blocked CLAUDE.md && nblocked=$((nblocked + 1))
[ -n "$new_attrs" ] && blocked .gitattributes && nblocked=$((nblocked + 1))
[ -n "$ignore_msg" ] && blocked .gitignore && nblocked=$((nblocked + 1))
if [ "$nblocked" -gt 0 ]; then
  echo "✘ dừng: $nblocked file không ghi được. Sửa các đường dẫn trên rồi chạy lại (chưa đổi gì trong repo)." >&2
  exit 1
fi

conflicts=0
updated=()
for f in "${files[@]}"; do
  listed "$f" "$pin_kept" && continue
  if [ -e "$target/$f" ] && ! cmp -s "$kit/$f" "$target/$f"; then
    if kit_had "$f"; then
      updated+=("$f")
    elif [ "$force" = "--force" ]; then
      echo "⚠ ghi đè $f: bản trong repo khác bản của kit" >&2
    else
      echo "✘ $f đã tồn tại và khác bản của kit" >&2
      conflicts=$((conflicts + 1))
    fi
  fi
done
if [ "$conflicts" -gt 0 ]; then
  echo "✘ dừng: $conflicts file trùng. Đổi tên file của bạn, hoặc chạy lại với --force để ghi đè." >&2
  exit 1
fi

# Gộp settings.json TRƯỚC khi chép file: JSON hỏng thì dừng mà repo đích chưa bị đụng tới.
merged=""
if [ -f "$settings" ] && [ -n "$py" ]; then
  merged="$work/settings.json"
  errf="$work/err"
  # Heredoc không đặt trong $(...): bash 3.2 (macOS) parse sai trường hợp đó.
  if ! "$py" -I - "$kit/.claude/settings.json" "$settings" "$merged" "$target" > "$work/raised" 2>"$errf" <<'PYEOF'
import json, os, re, sys
kit = json.load(open(sys.argv[1], encoding="utf-8"))
# utf-8-sig: chấp nhận BOM mà Notepad trên Windows hay thêm vào đầu file.
raw = open(sys.argv[2], "rb").read()
cur = json.loads(raw.decode("utf-8-sig"))
before = json.loads(raw.decode("utf-8-sig"))
perm = cur.setdefault("permissions", {})
for key in ("allow", "deny"):
    rules = perm.setdefault(key, [])
    for rule in kit["permissions"][key]:
        if rule not in rules:
            rules.append(rule)
# Luật allow kit từng có rồi bỏ, vì `--output=<file>` ghi đè được file mà không hỏi: có thể là luật của dự án nên chỉ báo.
for rule in ("Bash(git diff *)", "Bash(git log *)", "Bash(git show *)"):
    if rule in perm["allow"] and rule not in kit["permissions"]["allow"]:
        print("allow", rule)
# So hook theo tên file, không theo cả câu lệnh: `bash "$CLAUDE_PROJECT_DIR/.claude/hooks/x.sh"` cũng là hook x.sh của kit.
# Chỉ tính khi đường dẫn là của dự án này (tương đối, CLAUDE_PROJECT_DIR, đường tuyệt đối của repo đích): x.sh ở thư mục nhà
# hay repo khác không thay được hook của dự án. validate-kit.sh có bản y hệt (file chạy riêng ở repo đích), sửa thì sửa cả hai.
def hook_name(cmd, root):
    roots = {p.replace("\\", "/").rstrip("/") for p in (root, os.path.realpath(root))}
    roots |= {"/" + p[0].lower() + p[2:] for p in roots if p[1:2] == ":"}
    own = [r"\./", r"\$\{?(?:env:)?CLAUDE_PROJECT_DIR(?::?-[^}]*)?\}?/", "%CLAUDE_PROJECT_DIR%/", r"\$\(git rev-parse --show-toplevel\)/"] + [re.escape(p + "/") for p in roots]
    cmd = re.sub(r"[\"\x27]", "", cmd or "").replace("\\ ", " ").replace("\\", "/")
    m = re.search(r"(?:^|[\s;&|(])(?:" + "|".join(own) + r")?\.claude/hooks/([\w.-]+)", cmd, re.I if os.name == "nt" else 0)
    return m.group(1) if m else None
hooks = cur.setdefault("hooks", {})
for event, groups in kit["hooks"].items():
    existing = hooks.setdefault(event, [])
    for group in groups:
        want = {hook_name(h["command"], sys.argv[4]): h.get("timeout") for h in group["hooks"]}
        same = [g for g in existing if any(hook_name(h.get("command"), sys.argv[4]) in want for h in g.get("hooks", []))]
        if not same:
            existing.append(group)
            continue
        # Timeout thấp hơn mức kit cần: nâng, và in "tên cũ mới" (chỉ ASCII) để installer báo. Không đặt thì giữ mặc định.
        for h in (h for g in same for h in g["hooks"]):
            name, old = hook_name(h.get("command"), sys.argv[4]), h.get("timeout")
            if isinstance(old, (int, float)) and old < (want.get(name) or 0):
                h["timeout"] = want[name]
                print(name, old, want[name])
        # Đã có hook của kit (bản cũ): thêm vào matcher những tool kit mới cần (vd PowerShell), giữ phần riêng.
        if "matcher" in group:
            for g in same:
                if (g.get("matcher") or "") in ("", "*"):
                    continue  # đã khớp mọi tool
                have = [t for t in g["matcher"].split("|") if t]
                g["matcher"] = "|".join(have + [t for t in group["matcher"].split("|") if t not in have])
out = {"$schema": cur.pop("$schema", kit.get("$schema"))}
out.update(cur)
if out == before and not raw.startswith(b"\xef\xbb\xbf"):
    # Không có gì để gộp: giữ nguyên byte (dòng kết thúc CRLF của kit clone với autocrlf=true, cách xuống dòng riêng),
    # để cài lại không làm git diff hiện cả file. Có BOM thì vẫn ghi lại để bỏ BOM như trước.
    open(sys.argv[3], "wb").write(raw)
    sys.exit(0)
# Ghi theo dòng kết thúc của đa số dòng trong file đang có (CRLF thì giữ CRLF).
with open(sys.argv[3], "w", encoding="utf-8", newline="\r\n" if raw.count(b"\r\n") * 2 > raw.count(b"\n") else "\n") as fh:
    json.dump(out, fh, ensure_ascii=False, indent=2)
    fh.write("\n")
PYEOF
  then
    echo "✘ không đọc được .claude/settings.json nên chưa chép gì: $(tail -n 1 "$errf")" >&2
    echo "  Sửa file (JSON chuẩn, không comment) rồi chạy lại, hoặc gộp tay theo $kit/.claude/settings.json" >&2
    exit 1
  fi
fi

ncopied=0
for f in "${files[@]}"; do
  listed "$f" "$pin_kept" && continue
  listed "$f" "$pinned" && echo "⚠ $f có trong kit-pinned nhưng chưa có trong repo: đã chép bản của kit" >&2
  stage "$kit/$f" "$f"
  ncopied=$((ncopied + 1))
done
settings_msg=""
if [ ! -f "$settings" ]; then
  stage "$kit/.claude/settings.json" .claude/settings.json
  settings_msg="✔ tạo .claude/settings.json"
elif [ -n "$merged" ]; then
  stage "$merged" .claude/settings.json
  settings_msg="✔ gộp permissions + hooks vào .claude/settings.json"
fi
flush
echo "✔ đã chép $ncopied file của kit"
if [ -n "$pin_kept" ]; then
  echo "• giữ nguyên $(printf '%s' "$pin_kept" | grep -c .) file ghim trong kit-pinned: của .claude/agent-team-kit.txt"
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    if cmp -s "$kit/$f" "$target/$f"; then echo "  $f"; else echo "  $f (khác bản kit hiện tại)"; fi
  done <<EOF
$pin_kept
EOF
fi
while IFS= read -r f; do
  [ -n "$f" ] || continue
  listed "$f" "$kit_list" || echo "⚠ kit-pinned có dòng không phải file của kit (bỏ qua, vẫn giữ trong mục): $f" >&2
done <<EOF
$pinned
EOF
if [ "${#updated[@]}" -gt 0 ]; then
  echo "✔ cập nhật ${#updated[@]} file kit mà dự án chưa sửa"
  printf '  %s\n' "${updated[@]}"
fi

if [ -n "$settings_msg" ]; then
  echo "$settings_msg"
  [ -f "$work/raised" ] && tr -d '\r' < "$work/raised" | while read -r name old new; do
    if [ "$name" = allow ]; then
      echo "⚠ kit đã bỏ luật allow $old $new: lệnh có --output=<file> ghi đè được file mà không hỏi. Không cần thì xoá khỏi permissions.allow trong .claude/settings.json" >&2
      continue
    fi
    echo "✔ nâng timeout của $name từ $old lên $new giây: thấp hơn thì hook có thể bị giết trước khi trả lời"
  done
else
  echo "⚠ không có Python: hãy gộp tay phần permissions + hooks từ $kit/.claude/settings.json" >&2
fi

# .claude/rules/agent-team.md: phần của kit chạy từ đầu file tới dòng dấu (dòng cuối của template).
rules_tpl="$kit/templates/agent-team-rules.md"
rules_mark='<!-- agent-team:kit-end'
# own_part <file cũ> <có dấu 0|1>: in phần dự án tự viết trong file cũ.
# Có dấu: mọi thứ sau dòng dấu đầu tiên, nguyên văn. Không có dấu (bản cài cũ): dòng trống + các mục
# heading # hoặc ## (ngoài code fence) mà template không có, nguyên văn; ### trở xuống thuộc mục cha.
# \r đi qua awk dưới dạng \001: gawk của Git for Windows bỏ \r khi đọc, phần riêng CRLF sẽ thành LF.
# LC_ALL=C cho cả ống: phần riêng có thể có byte không phải UTF-8 (Latin-1), mà ở locale UTF-8 tr và awk của macOS dừng
# ở byte đó (regex ~ của awk BWK), installer báo không đọc được. Mọi phép so ở đây là so byte, kết quả không đổi.
own_part() {
  LC_ALL=C tr '\r' '\001' < "$1" | LC_ALL=C awk -v has_mark="$2" -v mark="$rules_mark" '
    function is_heading(s,   t, c, n) { # cập nhật trạng thái code fence; 1 nếu s là heading cấp 1-2 ngoài fence
      t = s # fence được thụt tối đa 3 dấu cách (không dùng / ? ? ?/: mawk 1.3.4 chỉ khớp 1 dấu cách)
      if (match(t, /^ +/) && RLENGTH <= 3) t = substr(t, RLENGTH + 1)
      c = substr(t, 1, 1)
      n = 0
      if (c == "`" || c == "~") while (substr(t, n + 1, 1) == c) n++
      if (fence != "") {
        if (c == substr(fence, 1, 1) && n >= length(fence) && substr(t, n + 1) ~ /^[ \t]*$/) fence = ""
        return 0
      }
      if (n >= 3) {
        fence = substr(t, 1, n)
        return 0
      }
      return s ~ /^##?[ \t]/ || s ~ /^##?$/
    }
    FNR == 1 { fence = "" }
    { line = $0; sub(/(\r|\001)$/, "", line) }
    NR == FNR { if (is_heading(line)) { sub(/[ \t]+$/, "", line); kit[line] = 1 }; next }
    has_mark == 1 { if (after) print; else after = index(line, mark) == 1; next }
    is_heading(line) {
      sub(/[ \t]+$/, "", line)
      keep = !(line in kit)
      if (keep && !kept++) print ""
    }
    keep
  ' "$rules_tpl" - | LC_ALL=C tr '\001' '\r'
}

kept="CLAUDE.md đã có nên giữ nguyên; "
if [ ! -f "$target/CLAUDE.md" ]; then
  put "$kit/templates/project-CLAUDE.md" CLAUDE.md
  echo "✔ tạo CLAUDE.md (điền các mục TODO)"
  kept=""
fi

if [ ! -f "$rules" ]; then
  put "$rules_tpl" .claude/rules/agent-team.md
  echo "✔ ${kept}quy ước đội ở .claude/rules/agent-team.md"
else
  has_mark=0
  LC_ALL=C grep -q "^$rules_mark" "$rules" && has_mark=1
  # Đọc hết phần riêng trước khi ghi. "x" giữ newline cuối mà $(...) cắt mất.
  if ! own="$(own_part "$rules" "$has_mark" && echo x)"; then
    echo "✘ không đọc được .claude/rules/agent-team.md nên chưa cập nhật nó" >&2
    exit 1
  fi
  own="${own%x}"
  { cat "$rules_tpl" && printf '%s' "$own"; } > "$work/rules.md" || write_failed .claude/rules/agent-team.md
  put "$work/rules.md" .claude/rules/agent-team.md
  if [ -n "$own" ]; then
    n=$(($(printf '%s' "$own" | wc -l)))
    echo "✔ ${kept}.claude/rules/agent-team.md: thay phần của kit, giữ $n dòng riêng của dự án"
  else
    echo "✔ ${kept}quy ước đội ở .claude/rules/agent-team.md"
  fi
  if [ "$has_mark" = 0 ]; then
    echo "  (bản cài cũ chưa có dòng $rules_mark -->: chỉ giữ được mục #/## mà template không có, sửa trong phần của kit đã bị thay; xem git diff)"
  fi
fi

# Kit cũ chép nguyên CLAUDE.md của kit sang dự án; mọi bản đó (11 bản, e053d71..ced0c81^) đều có cả ba chuỗi này.
# Dòng quy ước thứ ba phân biệt với CLAUDE.md riêng có /team-lead và bảng Rule ↔ Thứ thực thi do gardener hay /correct
# tạo; không dùng câu mô tả dự án của kit vì người dùng điền TODO thì câu đó bị thay.
if LC_ALL=C grep -qsF '/team-lead <task>' "$target/CLAUDE.md" && LC_ALL=C grep -qsF 'Rule ↔ Thứ thực thi' "$target/CLAUDE.md" &&
  LC_ALL=C grep -qsF 'Người viết không tự kiểm: verify và review bằng subagent mới' "$target/CLAUDE.md"; then
  echo "⚠ CLAUDE.md còn quy ước đội chép từ bản kit cũ, trùng với .claude/rules/agent-team.md (bản được cập nhật mỗi lần cài)." >&2
  echo "  Xoá các dòng đó khỏi CLAUDE.md, giữ phần riêng của dự án." >&2
fi

# .claude/agent-team-kit.txt: commit kit đã cài và file của kit, để biết repo nào đang dùng kit cũ.
# Không ghi ngày giờ: chạy lại cùng commit kit cho file y hệt.
commit=unknown
if [ -n "$kit_repo" ] && sha="$(git -C "$kit" rev-parse HEAD 2>/dev/null)"; then
  commit="$sha"
  [ -n "$(git -C "$kit" status --porcelain --untracked-files=no 2>/dev/null)" ] && commit="$sha-dirty"
fi
# File kit mà lần cài trước liệt kê (kit-files, kit-dropped), kit mới không còn nhưng repo vẫn có: báo, không
# xoá, ghi vào kit-dropped để lần sau vẫn báo. Chỉ đọc đường dẫn, không thực thi gì trong file.
prev=""
dropped=""
dropwarn=""
ndropped=0
if [ -f "$manifest" ]; then
  in_list=0
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%"$cr"}"
    hdr="${line%"${line##*[! 	]}"}"
    case "$hdr" in
      kit-files: | kit-dropped:) in_list=1; continue ;;
      kit-pinned:) in_list=0; continue ;;
    esac
    case "$line" in
      'kit-commit: '*) prev="${line#kit-commit: }" ;;
      '' | '#'*) ;;
      *)
        [ "$in_list" = 1 ] || continue
        # Dòng sửa tay không phải đường file của kit trong repo (../x, /tuyệt đối, C:\x, -rf, tên thư mục): bỏ qua.
        case "$line" in /* | -* | [A-Za-z]:* | .. | ../* | */.. | */../* | ./* | */./* | *//*) continue ;; esac
        [ -f "$target/$line" ] || continue
        # Còn trong kit mới, hoặc đã có trong danh sách (file sửa tay có thể lặp dòng).
        case "$nl$kit_list$nl$dropped" in *"$nl$line$nl"*) continue ;; esac
        dropped="$dropped$line$nl"
        # Người dùng ghim: vẫn ghi trong kit-dropped (bỏ ghim thì lần sau còn báo), không báo xoá.
        case "$nl$pinned" in *"$nl$line$nl"*) continue ;; esac
        dropwarn="$dropwarn$line$nl"
        ndropped=$((ndropped + 1))
        ;;
    esac
  done < "$manifest"
fi
{
  echo "# Bản Agents-Team-coding cài vào repo này. install-kit.sh ghi file này; chỉ sửa tay mục kit-pinned: (mỗi dòng một file kit giữ nguyên khi cài lại)." &&
    echo "# Kit có gì mới: git -C <thư mục kit> log --oneline <kit-commit>..HEAD -- .claude scripts templates" &&
    echo "kit-commit: $commit" &&
    echo "kit-files:" &&
    printf '%s\n' "$kit_list" &&
    echo "kit-dropped:" &&
    printf '%s' "$dropped" &&
    echo "kit-pinned:" &&
    printf '%s' "$pinned"
} > "$work/manifest" || write_failed .claude/agent-team-kit.txt
put "$work/manifest" .claude/agent-team-kit.txt
short() { case "$1" in *-dirty) printf '%s-dirty' "${1:0:7}" ;; *) printf '%s' "${1:0:7}" ;; esac; }
# Bản đã cài mới hơn kit đang dùng (kit-commit không phải tổ tiên của HEAD của kit): file trùng bản mới hơn sẽ được
# "cập nhật" về bản cũ. Commit lạ với kit (đã xoá, kit khác) hay kit clone nông (lịch sử bị cắt, merge-base không
# biết commit cũ có là tổ tiên không) thì không kết luận.
prev_sha="${prev%-dirty}"
if [ -n "$kit_repo" ] && [ -n "$prev_sha" ] && [ "$prev_sha" != unknown ] &&
  [ "$(git -C "$kit" rev-parse --is-shallow-repository 2>/dev/null)" = false ] &&
  git -C "$kit" cat-file -e "$prev_sha^{commit}" 2>/dev/null &&
  ! git -C "$kit" merge-base --is-ancestor "$prev_sha" HEAD 2>/dev/null; then
  echo "⚠ kit đang ở bản cũ hơn bản đã cài (đã cài $(short "$prev"), kit $(short "$commit")): file kit trong repo vừa được đưa về bản này." >&2
  echo "  Muốn giữ bản mới hơn thì git pull trong thư mục kit rồi cài lại, hoặc git restore các file đó." >&2
fi
was=""
[ -n "$prev" ] && [ "$prev" != "$commit" ] && was=" (trước: $(short "$prev"))"
echo "✔ .claude/agent-team-kit.txt: kit $(short "$commit")$was"
if [ "$ndropped" -gt 0 ]; then
  echo "⚠ kit đã bỏ $ndropped file mà repo này vẫn còn. Dự án không dùng thì xoá (git rm):" >&2
  printf '%s' "$dropwarn" | sed 's/^/  /' >&2
fi

if [ -n "$new_attrs" ]; then
  eol=""
  [ -s "$attrs" ] && [ -n "$(tail -c 1 "$attrs")" ] && eol="$nl"
  { [ ! -f "$attrs" ] || cat "$attrs"; } > "$work/attrs" && printf '%s*.sh text eol=lf\n' "$eol" >> "$work/attrs" ||
    write_failed .gitattributes
  put "$work/attrs" .gitattributes
  echo "✔ .gitattributes: giữ LF cho *.sh (Windows)"
fi

if [ -n "$ignore_msg" ]; then
  put "$sim_ignore" .gitignore
  printf '%s' "$ignore_msg"
fi

sh_files=()
for f in "${files[@]}"; do
  listed "$f" "$pin_kept" && continue
  case "$f" in *.sh) sh_files+=("$f") ;; esac
done
# Script đã theo dõi: chỉ đặt bit chạy cho blob đang có trong index (--cacheinfo, không đọc lại file; update-index
# --chmod thì đọc lại và stage cả nội dung), để git diff vẫn hiện thay đổi của kit. Script mới: stage với bit chạy.
# Giữ được bit chạy cả khi commit từ Windows.
cache=()
untracked=()
for f in "${sh_files[@]}"; do
  # File là symlink hay nằm dưới symlink (.claude trỏ ra ngoài repo): git không theo dõi được, và làm hỏng cả lệnh git add.
  d="$f"
  while [ ! -L "$target/$d" ] && [ "$d" != "${d%/*}" ]; do d="${d%/*}"; done
  [ -L "$target/$d" ] && continue
  entry="$(git -C "$target" ls-files -s -- "$f" 2>/dev/null)"
  case "$entry" in
    100755\ *) ;;
    # Chỉ khi đúng một dòng ở stage 0; file đang conflict (stage 1..3) thì add như cũ.
    # --cacheinfo tính đường dẫn từ gốc repo (ls-files và add thì từ $target): thêm $pre khi đích là thư mục con.
    100644\ *\ 0"	"*) sha="${entry#* }"; cache+=(--cacheinfo "100755,${sha%% *},$pre$f") ;;
    *) untracked+=("$f") ;;
  esac
done
set_x=0
if [ "${#cache[@]}" -gt 0 ]; then
  if git -C "$target" update-index "${cache[@]}" 2> "$work/git"; then
    set_x=$((set_x + ${#cache[@]} / 2))
  else
    echo "⚠ chưa đặt được quyền chạy trong git cho script của kit: $(head -n 1 "$work/git")" >&2
  fi
fi
if [ "${#untracked[@]}" -gt 0 ]; then
  if git -C "$target" add --chmod=+x -- "${untracked[@]}" 2> "$work/git"; then
    set_x=$((set_x + ${#untracked[@]}))
  else
    echo "⚠ chưa stage được script của kit với quyền chạy: $(head -n 1 "$work/git")" >&2
  fi
fi
[ "$set_x" -gt 0 ] && echo "✔ đặt quyền chạy trong git cho $set_x script (giữ được cả khi commit từ Windows)"

echo
echo "Bước tiếp theo trong $target:"
[ -f "$target/scripts/check.local.sh" ] || echo "  1. Tạo scripts/check.local.sh (lint + test nhanh của dự án)"
echo "  2. ./scripts/check.sh"
if [ -z "$(git -C "$target" status --porcelain 2>/dev/null)" ]; then
  echo "  3. Repo không có gì đổi so với HEAD: không cần commit."
else
  echo "  3. git status và git diff HEAD để xem kit đổi gì, rồi git add -A && git commit -m \"chore: cài bộ agent team\""
fi
