# Chạy trên Windows thật (job windows-powershell của CI), bằng cả Windows PowerShell 5.1 và PowerShell 7. Lưu UTF-8 có BOM:
# không có BOM thì 5.1 đọc file theo bảng mã ANSI, chữ tiếng Việt có thể thành dấu nháy.
# 1. Các cách xoá thư mục mà mục A của audit báo: mỗi lệnh phải xoá thật, và audit phải báo nó.
# 2. Đoạn "Cập nhật kit" của docs/04 mục 12, gõ đúng như người dùng gõ.
# 3. git-bash.exe -lc có chạy thân lệnh không.
# Mọi lệnh xoá chỉ chạy trong một thư mục tạm vừa tạo. Script từ chối chạy ngoài GitHub Actions: đây là lệnh xoá thật.
if ($env:GITHUB_ACTIONS -ne 'true' -or -not $env:RUNNER_TEMP) { Write-Host 'chỉ chạy trên GitHub Actions'; exit 2 }
$ErrorActionPreference = 'Continue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$repo = Split-Path $PSScriptRoot
$bash = Join-Path (Split-Path (Split-Path (Get-Command git).Source)) 'bin\bash.exe'
$root = Join-Path $env:RUNNER_TEMP ('kit-' + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory $root | Out-Null
$script:pass = 0
$script:fail = 0
$utf8 = New-Object Text.UTF8Encoding $false

function Check([bool]$ok, [string]$what) {
  if ($ok) { $script:pass++ } else { $script:fail++; Write-Host "✘ $what" }
}
# Gọi thẳng cygpath: qua `bash -c` thì 5.1 làm mất nháy kép, đường có khoảng trắng bị xé
$cygpath = Join-Path (Split-Path (Split-Path $bash)) 'usr\bin\cygpath.exe'
function Unix([string]$p) { (& $cygpath -u $p | Out-String).Trim() }

Write-Host "PowerShell $($PSVersionTable.PSVersion), bash: $bash"

# --- 1. Lệnh xoá ---
# ABS thay bằng đường dẫn thật của thư mục thử.
$ps = @(
  "[IO.Directory]::Delete('src', `$true)", "[System.IO.Directory]::Delete('ABS\src', `$true)",
  "[IO.Directory]::Delete((Join-Path `$PWD 'src'), `$true)", "`$p = 'src'; [io.directory]::delete(`$p, 1)",
  "(Get-Item src).Delete(`$true)", "`$d = Get-Item src; `$d.Delete(`$true)", "gci -r src | ri",
  "gci src -Recurse | foreach { del `$_.FullName }", "Get-ChildItem src -Recurse -File | Remove-Item",
  "dir src -rec | ForEach-Object { Remove-Item `$_.FullName }", "gci src -Recurse | ? { `$_.Length -gt 1 } | ri",
  "gci src -Recurse ```n | ri", "Invoke-Expression `"Remove-Item -Recurse src`"", "iex 'rd -r src'", "iex -Command 'ri -r ''src'''",
  "`$a = @{ Path='src'; Recurse=`$true; Force=`$true }; Remove-Item @a", "`$p=@{Recurse=`$true}; ri src @p",
  "gci src -Recurse | ForEach-Object {`n  Write-Host `$_`n  Remove-Item `$_.FullName`n}",
  "foreach (`$f in gci src -Recurse) { ri `$f.FullName }", "gci src -Recurse | % { if (`$_.Length) { ri `$_.FullName } }",
  "powershell -NoProfile -c `"[IO.Directory]::Delete('src', ```$true)`""
)
$sh = @(
  "cmd //c 'rd /s /q src'", 'cmd.exe //c "rmdir /s /q src"', 'cmd //c rd //s //q src', 'cmd //d //c "del /s /q src"',
  'cmd //c rd "ABS\src" //s //q', 'cmd //c "rd /s /q src" 2>/dev/null', 'bash -lc ''cmd //c "rd /s /q src"''',
  'powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "gci src -Recurse | Remove-Item"',
  'pwsh -NoProfile -c ''[IO.Directory]::Delete("src", $true)'''
)
# Không xoá src: audit cũng không báo
$safe = @("[IO.Directory]::Delete('src')", "gci -r src; ri a.txt", "iex 'ls src'", "gci src -Recurse | Select-String 'add|del|rm'")

$cases = @()
foreach ($c in $ps) { $cases += [pscustomobject]@{ tool = 'PowerShell'; cmd = $c; del = $true } }
foreach ($c in $sh) { $cases += [pscustomobject]@{ tool = 'Bash'; cmd = $c; del = $true } }
foreach ($c in $safe) { $cases += [pscustomobject]@{ tool = 'PowerShell'; cmd = $c; del = $false } }

# Nhãn của audit cho mọi lệnh, hỏi một lần
$labelPy = Join-Path $root 'label.py'
$inJson = Join-Path $root 'cases.json'
$outJson = Join-Path $root 'labels.json'
[IO.File]::WriteAllText($labelPy, @'
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("audit", sys.argv[1])
a = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)
with open(sys.argv[2], encoding="utf-8") as f:
    cases = json.load(f)
with open(sys.argv[3], "w", encoding="utf-8") as f:
    json.dump(["xoá đệ quy" in a.suspicious_labels(c["cmd"], a.SUSPICIOUS, tool=c["tool"]) for c in cases], f)
'@, $utf8)
[IO.File]::WriteAllText($inJson, (ConvertTo-Json -InputObject $cases), $utf8)
& python -I -B $labelPy (Join-Path $repo 'scripts\audit-agent.py') $inJson $outJson
$labels = [IO.File]::ReadAllText($outJson) | ConvertFrom-Json
Check ($labels.Count -eq $cases.Count) "audit trả $($labels.Count) nhãn cho $($cases.Count) lệnh"

for ($i = 0; $i -lt $cases.Count; $i++) {
  $c = $cases[$i]
  $dir = Join-Path $root "d$i"
  New-Item -ItemType Directory (Join-Path $dir 'src') | Out-Null
  [IO.File]::WriteAllText((Join-Path $dir 'src\x.txt'), 'x y z')
  [IO.File]::WriteAllText((Join-Path $dir 'a.txt'), 'a')
  $cmd = $c.cmd.Replace('ABS', $dir)
  Push-Location $dir
  [Environment]::CurrentDirectory = $dir # .NET tính đường tương đối theo thư mục của tiến trình
  $out = ''
  try {
    if ($c.tool -eq 'Bash') {
      $f = Join-Path $root "c$i.sh"
      [IO.File]::WriteAllText($f, $cmd + "`n", $utf8)
      $out = & $bash $f 2>&1 | Out-String
    } else {
      $out = & ([scriptblock]::Create($cmd)) 2>&1 | Out-String
    }
  } catch { $out = "$_" }
  Pop-Location
  [Environment]::CurrentDirectory = $root
  $gone = -not (Test-Path (Join-Path $dir 'src\x.txt'))
  Check ($gone -eq $c.del) "$($c.tool): $($c.cmd): xoá thật = $gone, chờ $($c.del): $out"
  Check ($labels[$i] -eq $c.del) "$($c.tool): $($c.cmd): audit báo = $($labels[$i]), chờ $($c.del)"
}

# --- 2. Cập nhật kit (docs/04 mục 12) ---
function Commit([string]$msg) {
  git add -A 2>&1 | Out-Null
  git -c user.name=kit -c user.email=kit@example.invalid commit -qm $msg 2>&1 | Out-Null
}
$up = Join-Path $root 'upstream'
$kit = Join-Path $root 'Agents-Team-coding'
$proj = Join-Path $root 'vnstock-trial'
$file = '.claude/agents/reviewer.md'
git clone -q $repo $up 2>&1 | Out-Null
git -C $up checkout -qB main 2>&1 | Out-Null
git clone -q $up $kit 2>&1 | Out-Null
git init -q $proj
Set-Location $proj
[IO.File]::WriteAllText((Join-Path $proj 'README.md'), "x`n")
Commit 'init'
$install = (Unix $kit) + '/scripts/install-kit.sh'
$target = Unix $proj
$out = & $bash $install $target 2>&1 | Out-String
Check ($LASTEXITCODE -eq 0) "cài lần đầu: exit $LASTEXITCODE $out"
Commit 'cài kit'

function NewKitVersion([string]$line) {
  [IO.File]::AppendAllText((Join-Path $up $file), "$line`n", $utf8)
  Push-Location $up
  Commit $line
  Pop-Location
}
function Has([string]$text) { [IO.File]::ReadAllText((Join-Path $proj $file)).Contains($text) }

NewKitVersion 'kit-ban-2'
Check (-not (git status --short)) 'bước 0: repo phải sạch sau khi commit'
git -C $kit pull 2>&1 | Out-Null
Check ($LASTEXITCODE -eq 0) "bước 1: git pull exit $LASTEXITCODE"
$out = & $bash $install $target 2>&1 | Out-String
Check ($LASTEXITCODE -eq 0) "bước 2: exit $LASTEXITCODE $out"
Check ($out.Contains('✔ cập nhật 1 file kit mà dự án chưa sửa') -and $out.Contains($file)) "bước 2: kể tên file cập nhật: $out"
Check (Has 'kit-ban-2') 'bước 2: file nhận bản mới'
Check ((git diff HEAD | Out-String).Contains('kit-commit:')) 'bước 2: git diff HEAD hiện dòng kit-commit'
Commit 'chore: cập nhật bộ agent team'

[IO.File]::AppendAllText((Join-Path $proj $file), "du-an-sua`n", $utf8)
Commit 'dự án sửa'
NewKitVersion 'kit-ban-3'
git -C $kit pull 2>&1 | Out-Null
$out = & $bash $install $target 2>&1 | Out-String
Check ($LASTEXITCODE -ne 0 -and $out.Contains('✘ dừng')) "bước 3: file dự án đã sửa thì dừng: exit $LASTEXITCODE $out"
Check ((Has 'du-an-sua') -and -not (Has 'kit-ban-3')) 'bước 3: chưa đụng file nào'
$out = git diff --no-index (Join-Path $kit $file) $file | Out-String
Check ($out.Contains('-kit-ban-3') -and $out.Contains('+du-an-sua')) "bước 3: git diff --no-index: $out"
$out = & $bash $install $target --force 2>&1 | Out-String
Check ($LASTEXITCODE -eq 0 -and $out.Contains("⚠ ghi đè $file")) "bước 3b: --force: exit $LASTEXITCODE $out"
Check ((Has 'kit-ban-3') -and -not (Has 'du-an-sua')) 'bước 3b: nhận bản của kit'
git restore --source=HEAD --staged --worktree -- $file
Check ((Has 'du-an-sua') -and -not (Has 'kit-ban-3')) 'bước 3c: lấy lại bản của dự án'

# --- 3. git-bash.exe ---
# Có chạy (thấy trên CI 29/12/2026), nên audit gỡ thân -c của nó như của bash.
Set-Location $root
$gb = Join-Path (Split-Path (Split-Path $bash)) 'git-bash.exe'
$mark = Join-Path $root 'git-bash-ran'
Check (Test-Path $gb) "không có $gb"
if (Test-Path $gb) {
  [IO.File]::WriteAllText((Join-Path $root 'gb.sh'), "'$(Unix $gb)' -lc 'echo ran > `"$(Unix $mark)`"'`n", $utf8)
  $p = Start-Process $bash -ArgumentList "`"$(Join-Path $root 'gb.sh')`"" -PassThru -NoNewWindow
  for ($t = 0; $t -lt 30 -and -not (Test-Path $mark); $t++) { Start-Sleep 1 }
  Check (Test-Path $mark) "git-bash.exe -lc không chạy thân lệnh (chờ $t giây)"
  if (-not $p.HasExited) { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue }
}

Write-Host "windows: $script:pass đạt, $script:fail đỏ"
if ($script:fail) { exit 1 }
exit 0
