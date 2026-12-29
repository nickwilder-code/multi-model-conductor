# 实施 Spec

规划者先核对代码地图中的关键调用路径，保留原始需求与现有兼容约束。每项决策附理由，把未确定事项放进 questions，不可用猜测替代契约。下面是格式示例，示例坐标需替换为实际仓库内容。

```json
{
  "requirement": "支持按状态筛选用户，缺省返回原有列表",
  "contracts": ["status 可省略，保持分页及权限过滤顺序"],
  "acceptance": ["省略 status 时结果与旧版一致", "无匹配返回空列表"],
  "anchors": {
    "query": {"path":"service.py","symbol":"lookup","lines":[1,2],"purpose":"现有分页入口"}
  },
  "tasks": {
    "api": {
      "goal": "扩展查询与回归测试",
      "read": ["query"],
      "writes": ["service.py","test_service.py"],
      "decisions": ["复用现有接口以保持客户端兼容"],
      "rejected": ["独立新接口会重复权限校验"],
      "excluded": ["登录模块已核对，无需重搜"],
      "non_goals": ["不改表结构或其他鉴权逻辑"],
      "steps": ["先补缺省与空结果用例", "在分页前应用筛选"],
      "tests": [{"command":"python3 -m unittest test_service","expect":"退出码 0，两种边界均通过"}],
      "questions": []
    }
  }
}
```

任务键使用账本 ID。每个任务独立列出必读锚点和具体文件写入范围，单个任务必读文件建议锁定在 3–5 个核心文件内（`handoff.py read` 在超过 5 个文件时会输出软警告，提示精简锚点或拆分任务）。rejected、excluded、questions 可省略。验收命令需由执行者对照项目规则确认，脚本不会执行。先解决阻塞性问题再派发。纯新增、没有任何可读代码的项目用同样的文字交接，标明无既有锚点，不伪造坐标。
