# 安装与 Agent 操作指南 · Agent installation

Use this guide only when the user asks to install, check or try this skill. Never dispatch workers during installation. Inspect the trusted source before running code. Work from the folder containing this file. Python 3.9+ with SQLite is required. On Windows substitute `py -3` for `python3`.

1. Read the name and description in [SKILL.md](SKILL.md). Ask for the target only if ambiguous. For Codex use `--agent codex`, for Claude Code use `--agent claude-code`. For a compatible shared skills directory use `--agent universal`. Use `--dest PATH` instead of an agent flag for a custom skills root. Do not install into all detected hosts.
2. Run `python3 install.py check --json`. Without an explicit flag, detection uses session environment hints. Exit 2 with choose_target means supply the appropriate explicit flag. Use the same flags on every step. Default scope is the current user. Append `--project /absolute/path/to/repo` only for a requested project install.
3. If missing and installation was requested, run `python3 install.py install --json`. If present, skip copying. On conflict or error stop and report the path. Never force overwrite, rename or delete an existing skill.
4. Run `python3 install.py verify --json`. Report the actual destination, status and offline result. This checks the files and runs a local recommendation on simulated capabilities. It does not prove the host has refreshed its skill list. Reopen the host session if needed. Do not grant model access or change credentials.
5. For a trial only use `python3 install.py demo --json`. No permanent installation, network access, API key or delegation is required.

## 中文快速操作

将可信 ZIP 解压或克隆到本地，进入含本文件的目录。只试用时运行 `python3 install.py demo --json`。需要安装时先检查，再安装、验证。以下是 Codex 个人安装示例。

```sh
python3 install.py check --agent codex --json
python3 install.py install --agent codex --dry-run --json
python3 install.py install --agent codex --json
python3 install.py verify --agent codex --json
```

- Codex 与 universal 对应用户或项目根下的 `.agents/skills`。Codex 个人模式也检查已有的 `$CODEX_HOME/skills` 或 `~/.codex/skills` 安装。Claude Code 使用 `.claude/skills`。自定义根目录下自动追加技能名称。
- `missing` 表示未安装，`planned` 为预览，`installed` 为新增，`present` 为文件一致，`verified` 为离线试用通过。只有 check 的 missing 属于正常查询。冲突、目标不明确或验证失败退出码为 2。自动识别只参考当前会话环境，不能确定时明确指定目标。
- 关闭并重新打开会话后，用 Codex 的 `$multi-model-conductor-v2` 或 Claude Code 的 `/multi-model-conductor-v2` 请求离线试用。若使用 T3 Code，选择实际运行的提供方。识别技能不等于拥有跨模型派发权限。
- 升级前先检查目标路径和本地修改，备份后将旧副本移出技能发现目录。卸载只移走本次安装目录，软链接只解除链接。安装器不操作原版、其他技能、用户密钥或运行记录。

References: [Codex](https://developers.openai.com/codex/skills/), [Claude Code](https://code.claude.com/docs/en/skills), [Skills CLI](https://github.com/vercel-labs/skills).
