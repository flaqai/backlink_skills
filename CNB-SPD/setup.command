#!/bin/bash
set -eu
umask 077
cd "$(dirname "$0")"
export PATH="$PATH:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin"
for cmd in git uv shasum; do
  command -v "$cmd" >/dev/null || { echo "请先安装 $cmd，再运行本文件。"; exit 1; }
done
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY
export UV_PROJECT="$PWD/apps/marketing/spd"
if [[ ! -e .git ]]; then
  echo "正在核对发行文件"
  shasum -a 256 -c SHA256SUMS >/dev/null || { echo "文件校验失败，请重新获取原始目录。"; exit 1; }
  files=()
  while read -r digest path; do
    [[ -f "$path" && ! -L "$path" ]] || exit 1
    files+=("$path")
  done < SHA256SUMS
  git init -q --template=
  git -c core.hooksPath=/dev/null add -f -- "${files[@]}" SHA256SUMS
  git -c core.hooksPath=/dev/null -c user.name=SPD -c user.email=local@example.invalid -c commit.gpgSign=false commit -qm "CNB SPD public baseline 059681b"
fi
[[ -d .git && ! -L .git ]] || { echo "请使用独立的本地目录。"; exit 1; }
git rev-parse --verify HEAD >/dev/null || { echo "本地初始化未完成，请使用新的干净副本。"; exit 1; }
uv sync --locked --python 3.12
uv run --locked python .agents/skills/spd-skill/index.py check
./spd ext validate
echo "自检通过。真实投递还需按 README.md 配置自己的品牌和浏览器。"
