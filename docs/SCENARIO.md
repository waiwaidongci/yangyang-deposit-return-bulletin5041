# 饮料包装押金回收公告条码的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`check-deposit-barcode` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-packaging-bulletin` | `accepted`、`rejected` |
| 2 | `review-quarantine` | `next_after_ordinal` |
| 3 | `publish-packaging-bulletin` | `revision`、`epoch` |
| 4 | `check-deposit-barcode` | `outcome`、`match_ids` |
| 5 | `issue-packaging-return-slip` | `outcome`、`revision`、`match_ids` |
| 6 | `post-notice` | `notice_epoch` |
| 7 | `check-deposit-barcode` | `outcome`、`match_ids` |
| 8 | `close-notice` | `notice_epoch` |
| 9 | `stage-packaging-bulletin` | `accepted`、`rejected` |
| 10 | `publish-packaging-bulletin` | HTTP 409 |
| 11 | `publish-packaging-bulletin` | `revision`、`epoch` |
| 12 | `check-deposit-barcode` | `outcome`、`match_ids` |
| 13 | `compare-deposit-bulletins` | `changes` |
| 14 | `rollback-packaging-bulletin` | `epoch` |
| 15 | `check-deposit-barcode` | `outcome`、`match_ids`、`notice_epoch` |
