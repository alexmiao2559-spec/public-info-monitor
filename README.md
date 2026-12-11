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

在客户端中注册下列 stdio 命令。使用运行环境里的 Python，并将脚本、配置文件和数据目录写成绝对路径。`--config` 指向操作者事先批准的来源清单，启动时读取，修改后重新启动。

~~~shell
python -B scripts/mcp_server.py --config local-config.json --data-root monitor-data
~~~

`collect_once` 和 `monitor_cycle` 仅采集启动时指定的来源，调用方只能传任务参数。MCP 直连配置的 URL，拒绝 HTTP 重定向，每个响应上限为 10 MB，PDF 上限为 200 页。订阅地址变更时，由操作者核对终点并更新配置。持续监测须由调用方显式设置 `continuous_monitoring_requested`。`pending_notifications` 返回队列，`record_notification_outcome` 只记录处理结果。邮件、聊天推送和调度由调用方接入。

## 依赖

使用 Feedparser 解析订阅、HTTPX 请求数据、Parsel 按 CSS 选择器解析静态网页、pypdf 读取 PDF、MCP Python SDK 连接客户端，并以 tzdata 支持 Windows 时区。依赖通过包管理器单独安装。旧配置中的 `"transport": "scrapling"` 仍可读取，更新后的实际请求由 HTTPX 发出，旧抓取器的网络指纹随之变化。
