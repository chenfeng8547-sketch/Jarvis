# 📘 贾维斯_公开 — 学习日志

> 本项目完整学习日志。全局 JOURNAL.md 只保留索引行，细节不会跨项目注入。

---


### 2026-11-30 — 贾维斯_公开

**📁 文件变更** (1 个)
- `.gitignore` [其他]

**🔧 命令** (9 条)
- `bash C:/Users/erkang/.vibe-learn/scripts/knowledge.sh touch "开源前安全收口" --label="git pus`
- `cd "D:\全z\贾维斯_公开" && echo "---.vibe-learn内容---" && find .vibe-learn -maxdepth 2 2>/d`
- `cd "D:\全z\贾维斯_公开" && echo "---查找敏感文件---" && find . -maxdepth 3 \( -name ".en`
- `cd "D:\全z\贾维斯_公开" && echo "---目录体积---" && du -sh . 2>/dev/null; echo "---各子�`
- `cd "D:\全z\贾维斯_公开" && git commit -q -m "feat: 初始化 Jarvis 桌面助理公开版源�`
- `cd "D:\全z\贾维斯_公开" && git init -b main 2>&1 && git add -A 2>&1 && echo "---暂存统计--`
- `cd "D:\全z\贾维斯_公开" && ls -la && echo "---GIT STATUS---" && git status 2>&1 | head -20`
- `echo "---glab---"; which glab 2>&1; echo "---ssh keys---"; ls ~/.ssh/ 2>&1; echo "---git config---";`
- `echo "---hust相关git配置---"; git config --list 2>&1 | grep -i -E "hust|D2023" || echo "(无)"; `

**💡 学到了什么**
- **记住这个概念**：`.gitignore` 就像一份「搬家不装箱清单」——git 打包时看见清单上的名字就自动跳过，密钥和本地垃圾因此不会被传到公开仓库。

**问题**：如果建仓库时勾了「Initialize with README」，我 push 会报什么错、为什么？
参考答案：报 `rejected — non-fast-forward`（或提示先 `git pull`），因为远程已有 README 那个初始提交，和本地提交没有共同祖先，两条历史对不上，git 拒绝覆盖，需要先 pull 合并或 rebase。

---

### 2026-11-30 — 贾维斯_公开

**🔧 命令** (2 条)
- `bash C:/Users/erkang/.vibe-learn/scripts/knowledge.sh touch "自建GitLab用PAT认证" --label="GCM `
- `git config --global credential.git.hust.edu.cn.provider generic && echo "已设置 provider=generic"`

**💡 学到了什么**
- **记住这个概念**：`.gitignore` 就像一份「搬家不装箱清单」——git 打包时看见清单上的名字就自动跳过，密钥和本地垃圾因此不会被传到公开仓库。

**问题**：如果建仓库时勾了「Initialize with README」，我 push 会报什么错、为什么？
参考答案：报 `rejected — non-fast-forward`（或提示先 `git pull`），因为远程已有 README 那个初始提交，和本地提交没有共同祖先，两条历史对不上，git 拒绝覆盖，需要先 pull 合并或 rebase。
推送被认证挡住了——不是仓库问题，是 Git Credential Manager（GCM）对这个自建 GitLab 实例没有 OAuth 配置，无法走浏览器授权。自建 GitLab 的标准解法是**用 Personal Access Token（PAT）做基本认证**。

我先强制 GCM 走基本认证，跳过 OAuth。
GCM 已切到基本认证，远程 `origin` 和 `main` 分支都在。本地这步（init + commit）早已做完，GitLab 那套「existing folder」命令里只剩 `push` 没成功，卡点就是认证。现在需要你生成一个 PAT：

**生成 PAT（一次性，1 分钟）**
1. 登录 git.hust.edu.cn → 右上头像 → **Preferences**（或直接访问 `https://git.hust.edu.cn/-/user_settings/personal_access_tokens`）
2. Token name 填 `jarvis-push`

---

### 2026-11-30 — 贾维斯_公开

**🔧 命令** (3 条)
- `bash C:/Users/erkang/.vibe-learn/scripts/knowledge.sh touch "自建GitLab用PAT认证" --label="GCM `
- `git config --global credential.git.hust.edu.cn.provider generic && echo "已设置 provider=generic"`
- `powershell.exe -NoExit -Command "Set-Location -LiteralPath 'D:\全z\贾维斯_公开'" 2>&1; echo "�`

**💡 学到了什么**
- **记住这个概念**：PAT（Personal Access Token）就是一把「临时密码」——GitLab 不让浏览器自动登录时，你把 PAT 当密码填进去，git 就认你了，还不用暴露真实登录密码。

**问题**：为什么 PAT 比直接填「真实登录密码」更安全？（提示：两个关键原因）
参考答案：一是 PAT 权限可裁剪（只给 write_repository，拿不到你的账户管理权限），二是 PAT 可以单独撤销/过期，泄露了删掉重发即可，不用改登录密码。
`cd existing_folder` 是 GitLab 指令里的**占位符**，意思是「进入你那个已存在的项目文件夹」——对你就是 `D:\全z\贾维斯_公开`，我们本地 git 已经在这里面了，不用再 cd。我帮你开一个命令行窗口，直接进到这个目录：
PowerShell 窗口已打开，位置就是项目目录（标题里的中文乱码只是控制台编码显示问题，路径是对的，不影响操作）。

**在那个窗口里，输入这一条并回车：**

```powershell
git push -u origin main
```

---
