# 🚗 小米汽车销售工作台（全自动微信采集整合版）

一套面向一线汽车销售顾问的**本地优先（Local-First）微信客户管理与 AI 跟进参谋系统**。

无需云服务器、无前端编译步骤，基于 **`weflow-cli` 本机微信只读增量采集 + 本地 SQLite + 可视化 Web 工作台 + 无状态双子代理（归档 & 参谋）**，自动将日常个人微信私聊、客户语音（SILK 自动转码 16kHz WAV）与朋友圈动态转化为结构化客户档案、深度用户画像、待履行承诺与每日跟进话术，并支持一键同步至 **飞书多维表格** 或 **Notion**。

![今日工作台桌面预览](docs/preview/desktop.png)

<p align="center">
  <a href="docs/preview/customers.png">📊 查看客户档案库截图</a> ·
  <a href="docs/preview/mobile.png">📱 查看分屏/窄屏模式截图</a> ·
  <a href="AGENTS.md">🤖 智能体全自动部署手册</a> ·
  <a href="skills/xiaomi-crm-daily/SKILL.md">⚙️ 本地每日工作流</a> ·
  <a href="skills/muse-cloud-followup/SKILL.md">📱 Muse 云端盯盘技能</a> ·
  <a href="skills/xiaomi-crm-daily/references/schema.md">📋 完整字段字典</a>
</p>

---

## 🤖 发给 WorkBuddy / 本机智能体的一键部署指令

直接把下面这段话发给本机的 **WorkBuddy**（或 Claude Code / Antigravity / Cursor），智能体会自动读懂仓库内的 `AGENTS.md` 完成全套安装与定时任务配置：

```text
请帮我克隆本仓库并完整阅读根目录的 AGENTS.md，按里面的步骤自动安装 weflow-cli 与本项目的 CRM 技能（需要我点开微信朋友圈或用管理员 PowerShell 扫密钥时请提示我操作），启动本地可视化工作台，试跑一轮微信增量同步验证，最后帮我配好每天早、午、晚的自动定时跟进任务。
```

---

## ✨ 核心功能亮点

- **🔄 本机个人微信无感增量采集（`weflow_bridge.py`）**
  - 自动跳过群聊（`@chatroom`）、公众号与系统号，仅增量提取私聊对话；
  - 自动将微信底层 `SILK v3` 语音解码为标准 `16kHz .wav` 供智能体转文字及网页原声回放；
  - 自动提取已缓存的客户朋友圈动态及**点赞、评论回复对话与打卡定位**，为销售提供家人决策链判断与自然的破冰切入点。
- **🎯 今日跟进工作台 & 双向承诺追踪**
  - 按「今日待办 / 已逾期 / 暂缓 / 已完成」清晰分层，内置一键复制的微信参考话术；
  - 自动识别对话中的明确承诺（如*“明早十点前发您月供对比”*），生成带原话依据的到期提醒。
- **🧠 20+ 项购车档案 + 朋友圈与长期记录立体画像**
  - 完整归档意向车型、配色、预算、置换/金融需求、关注竞品、决策人与核心顾虑；
  - 结合长期沟通活跃统计与朋友圈熟人互动，持续沉淀客户的**画像标签、人际关系与社交圈（家人共同拍板/老车主转介绍链路）、兴趣喜好、朋友圈生活轨迹、高频回复时段与决策风格**；销售手动修改过的字段自动加锁保护，不被后续 AI 覆盖。
- **🗂️ 待分类联系人分拣窗（省算力、防干扰）**
  - 身份不明确的新联系人自动进入「待分类」；一键标为「同事」或「非客户排除」后，后续在微信导出阶段直接跳过，零算力浪费。
- **☁️ 飞书多维表格 & Notion 一键建表同步**
  - 在网页设置中填入凭据即可一键自动创建云端标准表结构；工位电脑看本地面板，展厅试驾用手机飞书/Notion 随时查档案、勾完成。

---

## 🛠️ 手动快速启动参考（Windows）

1. **安装 `weflow-cli` 并提取本机微信只读密钥**：
   ```powershell
   npm install -g weflow-cli
   weflow-cli setup --yes --non-interactive

   # 保持电脑微信登录（先点开一次朋友圈窗口），在【管理员 PowerShell】执行一次：
   weflow-cli dbkey --scan --save
   ```
2. **安装 CRM 技能与语音解码环境**：
   ```powershell
   python install_skill.py --with-voice
   ```
3. **启动本地工作台**：
   双击 **`start_dashboard.cmd`**（默认打开 `http://127.0.0.1:8799`），点击右上角 **「同步微信」** 即可拉取最新对话（若只想预览模拟效果，可双击 **`start_demo.cmd`**）。
4. **（可选）配合 Muse AI 开启云端错峰提醒**：
   将 **[skills/muse-cloud-followup/SKILL.md](skills/muse-cloud-followup/SKILL.md)** 导入连接了 Notion / 飞书的 Muse AI，按其中内置的 `09:00`（早间作战单）与 `19:30`（晚间黄金档补漏）模板创建两条定时任务，与本地 `08:30` 采集错峰半小时无缝衔接。

## 📄 开源许可

[MIT License](LICENSE)
