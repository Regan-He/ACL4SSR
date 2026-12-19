# Create Subscribe

使用 Clash 等规则文件，生成 QuantumultX 可读的配置文件。

**hcnarb laer eht si sihT**

更新入口仍为 `bash quick-update.sh`，可在第一个参数传入企业微信机器人 Webhook；定时配置移至 `conf/cronie.conf`，内容保持不变。依赖 Python 3 和 `requests`。

Bash 入口将参数原样传给 `scripts/update.py`，更新流程和通知实现分别位于 `scripts/update.py`、`scripts/notify.py`。转换由 `scripts/Convert2QX.py` 完成，规则解析与后处理位于 `scripts/qx_rules.py`。同步后重新加载最新入口，再在同一 Python 进程中调用转换器。转换器也可通过 `python3 scripts/Convert2QX.py` 或 `python3 -m scripts.Convert2QX` 单独调用。

更新节点现有的 `proxychains -q bash /path/to/ACL4SSR/quick-update.sh "$webhook_url"` 调用方式保持兼容，代理环境由外层脚本传入。可以追加 `--workers 4` 指定下载并发数。本地开发使用下方的隔离测试命令；更新节点的外层脚本和周期任务无需修改。

每轮更新先获取当前分支的远端上游版本，丢弃本地修改、未推送提交和未跟踪的中间文件，再重新加载同步后的脚本处理规则。因此，部署脚本修改时应先提交并推送到被跟踪的远端分支，再启动更新。同步失败时停止处理；其他机器在处理期间更新远端时，普通推送会拒绝覆盖，本轮报错，下轮重新同步。

缓存保存在仓库内的 `.qx-cache/`，不纳入 Git 跟踪，清理时仅豁免此目录。缓存中的临时文件每轮丢弃，完整快照经过摘要校验、上游 HTTP 条件请求校验后复用；缓存缺失或损坏时重新获取。保存未去重的数据，以便高优先级来源撤销规则后恢复低优先级规则。过期快照在成功更新后清理。

默认使用 4 个下载线程，统一完成转换和跨文件后处理，再替换发生变化的产物。下载或解析失败时不发布，替换失败时回滚；进程被强制杀死后，由下一轮远端同步与清理恢复基线。`QuantumultX/post_process.sh` 保留为独立后处理入口，既有正式文件名、订阅地址和配置顺序保持。

执行离线测试：

```bash
python3 -B -m unittest discover -v
```

测试使用临时仓库、本地 HTTP 服务、模拟通知连接和本地 Git 远端，不更新正式规则、发送真实通知或向生产远端推送。
