# 公开信息监测

读取指定来源，将每次采集结果保存到本地 SQLite。首次监测建基线，后续相同内容跳过提醒，内容变更进入本地通知队列。支持 RSS、Atom、JSON、静态 HTML 和具有文字层的 PDF。可通过命令行或 MCP 运行。

## 运行样例

使用 Python 3.11 或更新版本及独立虚拟环境。样例用环回地址和虚构 RSS，验证基线、去重、内容变化、本地通知队列和 MCP。

~~~shell
python -m pip install -r requirements.txt
python -B examples/verify.py
~~~

## 监测自己的来源

把 `examples/source.template.json` 复制为 `local-config.json`，将 URL 换为要订阅的公开 feed。每次运行执行一个周期。用系统调度器重复执行同一命令即可按时间检查。

~~~shell
python -B scripts/monitor.py validate-config --config local-config.json
python -B scripts/monitor.py run --config local-config.json --data-dir monitor-data --mode monitor
python -B scripts/notify_bridge.py pending --data-dir monitor-data
~~~

`--mode once` 采集和保存历史。监测模式将新内容、变更候选和采集故障写入本地队列。报告位于 `monitor-data/latest-report.md`，机器可读结果位于同目录的 `result.json`。当前报告使用北京时间，原始来源只给日期时保留日期精度。

## MCP

在客户端中注册下列 stdio 命令。使用运行环境里的 Python，以及脚本和数据根目录的绝对路径。

~~~shell
python -B scripts/mcp_server.py --data-root monitor-data
~~~

`collect_once` 运行一次采集。`monitor_cycle` 按任务 ID 维护历史，持续监测须由调用方显式设置 `continuous_monitoring_requested`。`pending_notifications` 返回队列，`record_notification_outcome` 只记录处理结果。邮件、聊天推送和调度由调用方接入。

## 依赖

使用 Feedparser 解析订阅、HTTPX 请求数据、Scrapling 解析静态网页、pypdf 读取 PDF、MCP Python SDK 连接客户端，并以 tzdata 支持 Windows 时区。依赖通过包管理器单独安装。
