# 工作区审计

V2 的 audit 和 cleanup 都只读，后者仅保留预览语义。拒绝 --apply、批量移除、分支删除和临时文件删除。无清单时只盘点。创建工作区时由主控在仓库外的私有任务目录记录 resources.json，仅登记宿主明确返回的本次资源。路径使用真实绝对路径，repo 为主工作区。base_commit 使用创建时完整提交哈希。无法确认归属就不登记。

```json
{"run_id":"run-001","repo":"/work/main","owned_worktrees":[
  {"path":"/work/task-1","branch":"task-1","base_commit":"0123456789012345678901234567890123456789"}
]}
```

```bash
python3 scripts/worktree_audit.py audit --repo "$TARGET_CHECKOUT" --target HEAD \
  --run-id run-001 --manifest "$PRIVATE_DIR/resources.json"
```

主工作区不参与清理。PROTECTED 为当前工作区，UNOWNED 为其他任务。BLOCKED、Git 错误、缺失工作区、任务仍在执行或归属不明时保留现场。REVIEW_ONLY 仅表示当前检查未发现差异，仍须核对宿主任务状态与来源。摘取提交或压缩合并后历史可能不同，人工核对补丁与测试，不重复合入。忽略文件也阻止通过，不打印文件内容。
