`617364b`（main 上 PR #4 的合并提交）的调度服务代码原样拷贝，只给兼容测试用（`tests/test_scheduler_compat.py`）：
回退到旧调度服务时，它要能打开新版建的库，新版也要能打开它写的库。CI 是浅克隆拿不到历史，所以放在这里。不要改这几个文件。

来源：`git show 617364b:python/{tow_scheduler,tow_api,tow_files}.py`、`git show 617364b:api/openapi.json`。
