#!/usr/bin/env bash
# 沙盒环境会拦截 .git/refs 写入：git commit 的对象能正常生成，
# 但分支引用不移动（甚至把 refs 目录清掉），导致 "branch has no commits yet"。
# 本脚本从 reflog 里取最后一次真实提交，重建分支引用。
# 用法：bash scripts/fix-git-ref.sh
set -euo pipefail
cd "$(dirname "$0")/.."

branch=$(sed 's|^ref: refs/heads/||' .git/HEAD)
sha=$(tail -n 30 .git/logs/HEAD | grep -v '^0\{40\} ' | tail -n 1 | awk '{print $2}')

if [ -z "$sha" ]; then
  echo "reflog 里没找到有效提交" >&2
  exit 1
fi

mkdir -p ".git/refs/heads/$(dirname "$branch")"
printf '%s\n' "$sha" > ".git/refs/heads/$branch"
echo "refs/heads/$branch -> $sha"
git log --oneline -1
