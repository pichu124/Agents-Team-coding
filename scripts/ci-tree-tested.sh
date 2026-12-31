#!/usr/bin/env bash
# CI của kit, chỉ chạy khi push lên main: in "true" khi cây file của commit giống hệt đầu một PR đã merge mà workflow check.yml
# của PR đó đã xanh. Khi đó job portable bỏ qua, vì chạy lại đúng code cũ chỉ chiếm chỗ của PR sau (31/12: 5 job cùng lúc,
# job của PR #202 chờ tới 60 phút). Không chắc (API lỗi, thiếu quyền, commit không qua PR, cây khác) thì in "false": chạy đủ.
# CI của PR test cây của nhánh PR trộn với main, không phải cây của đầu nhánh. Hai cây đó chỉ chắc chắn giống nhau khi nhánh
# đã có mọi commit của main trước lúc merge, nên đòi thêm điều kiện này.
# Cần gh, GH_TOKEN (contents, pull-requests, actions: read), GITHUB_REPOSITORY, GITHUB_SHA.
set -uo pipefail

api="repos/${GITHUB_REPOSITORY:-}"
sha="${GITHUB_SHA:-}"
no() { # <lý do>
  printf 'chạy đủ: %s\n' "$1" >&2
  echo false
  exit 0
}
is_sha() { [[ "$1" =~ ^[0-9a-f]{40}$ ]]; }

is_sha "$sha" || no "không có GITHUB_SHA"
tree="$(gh api "$api/commits/$sha" --jq .commit.tree.sha)" || tree=""
is_sha "$tree" || no "không đọc được cây của $sha"
base="$(gh api "$api/commits/$sha" --jq '.parents[0].sha')" || base=""
is_sha "$base" || no "không đọc được commit trước của $sha"
heads="$(gh api "$api/commits/$sha/pulls" --jq '.[] | select(.merged_at != null) | .head.sha')" || no "không đọc được PR của $sha"
for head in $heads; do
  is_sha "$head" || continue
  [ "$(gh api "$api/commits/$head" --jq .commit.tree.sha)" = "$tree" ] || continue
  [ "$(gh api "$api/compare/$base...$head" --jq .behind_by)" = 0 ] || continue
  green="$(gh api "$api/actions/workflows/check.yml/runs?head_sha=$head&event=pull_request&status=success&per_page=1" --jq .total_count)" || continue
  if [[ "$green" =~ ^[1-9][0-9]*$ ]]; then
    printf 'bỏ qua portable: cây %s đã xanh ở PR (đầu nhánh %s)\n' "$tree" "$head" >&2
    echo true
    exit 0
  fi
done
no "không có PR nào cùng cây, đủ commit của main và đã xanh"
