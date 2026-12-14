# 小米汽车 · 销售工作台

面向个人销售的本地 CRM。SQLite 保存客户、任务和承诺，WorkBuddy 或其他本地 Agent 负责分批归档、给出建议。飞书多维表格、Notion 均为可选同步目标。无 VPS，无前端构建步骤。非小米官方产品。

**本版本已内置本机微信自动增量采集桥接（`weflow_bridge.py`）**，基于 `weflow-cli` 只读提取本机已登录个人微信的私聊消息、SILK 语音（自动转码 16kHz WAV）与朋友圈动态，同时保留文件收件箱导入能力。

## 🤖 发给 WorkBuddy / 本机智能体的一键部署指令

直接把本仓库拉到本地（或把仓库地址发给 WorkBuddy），发送下面这句话即可全自动引导安装：

```text
请先完整阅读仓库根目录的 AGENTS.md，按里面的步骤帮我自动安装 weflow-cli 与本项目的 CRM 技能（需要我点开微信朋友圈或用管理员 PowerShell 扫密钥时请提示我），启动本地可视化工作台，试跑一轮微信同步验证，最后帮我配好每天的自动定时跟进任务。
```

![独立演示工作台](docs/preview/desktop.png)

[客户库截图](docs/preview/customers.png) · [窄屏预览](docs/preview/mobile.png) · [部署说明](AGENTS.md) · [每日工作流](skills/xiaomi-crm-daily/SKILL.md) · [字段表](skills/xiaomi-crm-daily/references/schema.md)

## 先给销售看一眼

安装 Python 3.10+ 后，在 Windows 双击 **`start_demo.cmd`**。它会打开一个独立、临时的演示库，不读取正式客户库、不调用微信、不允许绑定云服务。可体验新建任务、改期、暂缓、完成、恢复、查看客户详情或履行承诺。关闭服务后演示修改不保留。

正式使用双击 **`start_dashboard.cmd`**。默认地址 `http://127.0.0.1:8799`，冲突时自动换端口。仅监听本机；窄屏布局便于分屏，手机远程查阅使用已配置的飞书或 Notion，而非电脑的回环地址。

```powershell
# 仅运行本地演示，不安装任何智能体
python skills/xiaomi-crm-daily/scripts/web_server.py --demo --open

# 首次安装或更新 WorkBuddy 的 CRM 技能和子代理，不改动外部数据源
python install_skill.py --target workbuddy --crm-only

# 仅当导出文件含 SILK 语音时，自动检测并补齐独立 CRM 语音环境
python install_skill.py --target workbuddy --crm-only --with-voice
```

**升级旧版本**：先退出旧工作台，更新项目和已安装的 Skill，再重启面板并新开一个助手会话。不要把旧版归档提示词与新版脚本混用。首次迁移旧库会在同级 `backups/` 留下当日 SQLite 备份。历史任务来源不明，按人工任务保护。旧云端已经存在的重复记录、已删除的笔记不会自动恢复。

## 先看工作台，再做自动化

1. **今日工作台**：按今日、逾期、暂缓、已完成、已取消或全部查看任务。可直接复制话术、改期、恢复；不会自动向客户发消息。
2. **客户库**：点击姓名查看档案、画像、历史消息和承诺。手动修改的字段受保护；修改下次跟进日期会建立或更新一条人工计划，清空日期只取消该计划。误排除的联系人可在「已排除」恢复，历史任务保留。
3. **待履行承诺**：记录谁答应了什么、原话依据和期限。带日期的承诺会生成关联提醒；在任一处确认完成会联动另一处。没有日期的承诺留在清单中，不编造时间。
4. **运行状态**：检查工作流是否完成、待归档消息、语音及云端积压。面板只负责展示和手动操作；定时 AI 分析需本地宿主支持定时任务。仅打开网页不会自动运行两个 Agent。

## 数据交接和任务调度

若已有获准处理的业务导出，可直接导入 UTF-8 JSON 数组、JSONL、CSV；无需额外数据源工具。

```json
{"contact_id":"C001","contact_name":"陈先生","message_id":"m1001","timestamp":"2026-12-14 15:30:00","sender":"sales","content":"我明天下午三点前给您发月供方案。"}
```

`sender` 为 `sales` 或 `customer`。用稳定的联系人编号，不用昵称作主键。相同联系人和消息编号重复导入会跳过。新联系人进入待分类。单文件 `import-file` 用于文本。含语音时用下面的收件箱导入器。

```powershell
python skills/xiaomi-crm-daily/scripts/crm_db.py import-file --file ".\examples\sales.jsonl"
python skills/xiaomi-crm-daily/scripts/crm_db.py status
```

### 每日收件箱（推荐）

将上游已获授权的业务文件放到 `~/.xiaomi-crm/inbox/`（自定义数据库时为库文件同级的 `inbox/`），打开工作台点「导入收件箱」，或运行：

```powershell
python skills/xiaomi-crm-daily/scripts/sync_wechat.py --days 2
```

支持 `--inbox "目录"`。只读取收件箱顶层的 JSON/JSONL/CSV，按文件内容和消息标识去重。`--days` 为兼容旧命令保留，不截断积压文件。该入口仅处理已导出的数据，不直接访问微信。语音行增加 `"msg_type":"voice","voice_path":"audio/m1001.silk"`（也支持 PCM WAV），音频需放在收件箱内，先写完附件再交付清单。转 WAV 后进入 `pending-voices`，识别文字由本机助手另行完成。失败文件修正后可重试。

见 [智能体部署和早午晚定时任务模板](AGENTS.md)。将下列任务交给本机已安装技能的助手，由用户选择时间，在业务数据交接后运行：

> 执行 xiaomi-crm-daily。按 SKILL.md 从 run-start 运行到 run-finish，确认本次数据覆盖，分批完成归档与参谋分析。异常时如实标为 partial 或 failed，并说明哪些数据尚未处理。只报告未完成承诺、今明试驾、逾期和最重要的三件事。

默认目录 `~/.xiaomi-crm/`，可用 `XIAOMI_CRM_HOME` 或 `XIAOMI_CRM_DB` 修改。运行记录保存在 `workflow_runs`；开始批次时每天备份一次数据库，保留最近 7 份（不含外部媒体）。同日最后一次简报与统计快照写入 `reports/`，即使没有建议也会生成。备份与数据库一样包含本地配置，不要将它们交给云端助手。

## 飞书和 Notion

在右上角「同步设置」绑定应用并建表，先手动验证，再按需启用自动推送。默认只传确认客户的业务属性和跟进任务，不推演示数据、聊天和朋友圈原文、扩展画像或原始微信账号。默认用 `XM-…` 客户编号代替原始标识。姓名、微信备注、顾虑、话术等业务文本仍会同步，**不等于匿名化**。

- **飞书**：本地 → 飞书单向更新。请在工作台修改任务状态。
- **Notion**：支持分页回拉已完成任务；不是全字段双向同步。打开「客户画像」或「聊天原文」后，下一次同步会在新旧客户页建立并增量刷新 **CRM 自动更新** 专属段落。原文包含最近 12 条消息和 5 条朋友圈；画像可单独启用。个人笔记请另起段落。程序不认领旧版正文；专属段落被人工修改、移动或归属不明时停止覆盖并报告异常。关闭开关或排除联系人不等于删除历史副本。
- **Muse**：不需要向 Muse 发入站请求。未来可让它只读已授权的客户表、任务表做提醒；本版未配置 Muse，也不将本地 JSON 销售快照自动上传为第三张表。

## 测试

```powershell
python -B -m unittest discover -s tests -v
```

测试使用临时 SQLite、合成业务消息和模拟 HTTP 响应，不需要真实客户、微信账号或云服务凭据。开源许可见 [LICENSE](LICENSE)。
