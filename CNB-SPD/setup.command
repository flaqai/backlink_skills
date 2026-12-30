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
if [[ ${1:-} == --install-to ]]; then
  [[ $# == 2 && "$2" == /* && ! -e "$2" && ! -L "$2" ]] || { echo "请指定不存在的绝对路径。"; exit 1; }
  shasum -a 256 -c SHA256SUMS >/dev/null || { echo "发行文件校验失败。"; exit 1; }
  mkdir -m 700 "$2"
  while read -r digest path; do
    [[ "$path" != /* && "/$path/" != */../* && -f "$path" && ! -L "$path" ]] || exit 1
    mkdir -p "$2/$(dirname "$path")"
    cp -p "$path" "$2/$path"
  done < SHA256SUMS
  cp SHA256SUMS "$2/"
  exec bash "$2/setup.command"
fi
if [[ -f .git ]] || { [[ -d .git ]] && ! git ls-files --error-unmatch .agents/skills/spd-skill/SKILL.md >/dev/null 2>&1; }; then
  echo '当前是关联工作树或未跟踪技能文件。请用 bash setup.command --install-to "$HOME/CNB-SPD-local" 独立安装，保留原工作区。'
  exit 1
fi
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
  git -c core.hooksPath=/dev/null -c user.name=SPD -c user.email=local@example.invalid -c commit.gpgSign=false commit -qm "CNB SPD local baseline"
fi
[[ -d .git && ! -L .git ]] || { echo "请使用独立的本地目录。"; exit 1; }
git rev-parse --verify HEAD >/dev/null || { echo "本地初始化未完成，请使用新的干净副本。"; exit 1; }
uv sync --locked --python 3.12
uv run --locked python .agents/skills/spd-skill/index.py check
./spd ext validate
sh ego/verify.sh
echo "离线自检通过。真实开批前请按 ego/开批指令.md 核对本批配置及运行中的 Ego 档案。"
