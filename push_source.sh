#!/bin/bash
# 推送源仓库到 GitHub（首次推送用）
set -euo pipefail
R="/Users/yyq/WorkBuddy/日常开发/ios-source"
cd "$R"

if [ ! -d .git ]; then
  echo "× $R 不是 git 仓库"; exit 1
fi

if ! ssh -o BatchMode=yes -T git@github.com >/dev/null 2>&1; then
  echo "× SSH 认证未通过：请先在 GitHub → Settings → SSH keys 添加公钥"
  echo "  （公钥文件：~/.ssh/id_ed25519_github.pub）"
  exit 1
fi

if git remote get-url origin >/dev/null 2>&1; then
  git remote set-url origin git@github.com:Gathin23/ios-source.git
else
  git remote add origin git@github.com:Gathin23/ios-source.git
fi

git push -u origin main
echo "✓ 推送完成：https://github.com/Gathin23/ios-source"
echo
echo "接下来："
echo "  1. 仓库 Settings → Pages → Source 选 GitHub Actions（工作流里也带了自动开启）"
echo "  2. Actions → 手动跑一次「更新源」→ 它会发 Release、部署 Pages、校验地址"
echo "  3. 手机上加源：https://Gathin23.github.io/ios-source/apps.json"
