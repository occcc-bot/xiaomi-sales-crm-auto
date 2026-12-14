# 小米汽车销售 CRM 字段规范与 7 大视图映射

## 一、客户资料库（SQLite `customers` 表 ↔ Notion / 飞书「客户资料库」）

| 中文名称 | SQLite 字段名 | 类型 / 规范枚举 | 示例值 |
| --- | --- | --- | --- |
| 微信唯一标识 | `wxid` | `TEXT PRIMARY KEY`（唯一幂等键） | `demo_contact_001` |
| 客户编号 | `customer_code` | 系统生成，默认代替原始 wxid 推送至云端 | `XM-AB1234567890` |
| 联系人角色 | `role` | `customer` / `colleague` / `ignored` / `pending`（待分类）/ `unknown`（旧数据） | `customer` |
| 人工保护字段 | `locked_fields` | JSON 数组，只读 | `["role","intent_model"]` |
| 建议可信度 | `advice_confidence` | 与档案 ai_confidence 分开 | `中` |
| 客户姓名 | `customer_name` | 称呼（优先从备注或聊天提取，如姓氏+先生/女士） | `张先生` |
| 微信备注 | `wx_remark` | 微信客户端设置的备注原值 | `演示-01-SU7` |
| 意向车型 | `intent_model` | `SU7` / `SU7 Pro` / `SU7 Max` / `SU7 Ultra` / `YU7` / `YU7 Pro` / `YU7 Max` / `待确认` | `SU7 Max` |
| 意向颜色 | `intent_color` | 海湾蓝 / 霞光紫 / 雅灰 / 橄榄绿 / 熔岩橙 / 珍珠白 / 钻石黑 / 寒武岩灰 / 流金粉 等 | `海湾蓝` |
| 预算范围 | `budget_range` | 价格区间文本 | `30–35 万` |
| 购车时间 | `purchase_timeline` | `一周内` / `一个月内` / `三个月内` / `半年以上` / `观望中` | `一个月内` |
| 购车用途 | `purchase_purpose` | 家庭通勤 / 个人代步 / 增购玩具 / 商务出行 等 | `家庭通勤` |
| 当前车辆 | `current_car` | 客户现开车型（无车填 `首购无车`） | `宝马 3 系` |
| 是否置换 | `is_trade_in` | `是` / `否` / `待确认` | `是` |
| 是否需要贷款 | `needs_loan` | `是` / `否` / `待确认` | `待确认` |
| 关注竞品 | `competitors` | 顿号分隔（映射多选标签） | `Model 3、极氪 007` |
| 核心关注点 | `core_focus` | 顿号分隔（续航、智驾、底盘、空间、交付周期、权益等） | `续航、底盘、交付周期` |
| 主要顾虑 | `main_concerns` | 阻碍下单的真实卡点 | `家人对安全性有疑虑` |
| 决策人 | `decision_makers` | 购车拍板人 | `本人及爱人` |
| 是否试驾 | `test_drive_status` | `未试驾` / `已预约试驾` / `已试驾` / `二次试驾` | `已试驾` |
| 预约试驾日期 | `scheduled_test_drive_at` | `YYYY-MM-DD`（无预约留空） | `2026-12-19` |
| 销售阶段 | `sales_stage` | `初步接触` / `需求沟通` / `邀约试驾` / `深度考虑` / `议价促单` / `已锁单` / `已交付` / `暂缓或战败` | `深度考虑` |
| 意向等级 | `intent_level` | `S`（准锁单）/ `A`（高意向）/ `B`（中意向）/ `C`（培育期）/ `D`（低意向） | `A` |
| 最后联系 | `last_contact_at` | `YYYY-MM-DD HH:MM`（脚本自动计算） | `2026-12-13 16:32` |
| 回复状态 | `awaiting_reply_status` | `我方待回` / `等待客户回复` / `已收尾` | `等待客户回复` |
| 下次跟进日期 | `next_followup_at` | `YYYY-MM-DD`（由参谋子代理刷新） | `2026-12-15` |
| 下次跟进说明 | `next_followup_label` | 自然时间描述 | `明天 10:00` |
| AI 建议 | `ai_suggestion` | 一句话核心推进策略 | `邀请夫妻共同试驾` |
| AI 置信度 | `ai_confidence` | `高` / `中` / `低` | `高` |
| 朋友圈线索 | `moments_insights` | 从客户近期朋友圈提炼的生活动态/兴趣/购车信号 | `周末带娃露营，关注后备箱空间` |
| 画像标签 | `persona_tags` | 顿号分隔的人物特征多选标签（长期累积） | `数码极客、二胎宝爸、老车主熟人圈` |
| 职业与家庭 | `occupation_family` | 职业行业与家庭成员结构 | `互联网研发主管，已婚一子，周末高频全家出游` |
| 人际与社交圈 | `social_relations` | 配偶/父母共同决策关系、朋友圈高频互动熟人、老车主转介绍网 | `爱人共同拍板；好友周先生系本店 SU7 Max 老车主高频互动` |
| 兴趣与喜好 | `hobbies_interests` | 兴趣爱好、生活方式、宠物/运动/饮品/智能家居偏好 | `湖畔露营、亲子骑行、米家数码、自驾游` |
| 朋友圈画像 | `moments_profile` | 发圈活跃频率、常晒生活轨迹/常去地点与互动圈层特征 | `周均 2 条，多为周末亲子露营打卡，家人与车友互动密集` |
| 沟通习惯与偏好 | `comm_habits` | 结合长期记录统计的活跃回复时段与偏好沟通方式 | `16:00–18:00 及晚 20:00 后活跃，偏好直接看数据方案` |
| 性格与决策风格 | `decision_style` | 消费决策性格与拍板习惯 | `理性体验驱动 + 家庭共识型，拍板前重视爱人安全认可` |
| 相处与攻单心法 | `persona_summary` | 立体人物侧写与销售避雷/切入建议 | `切忌单向催单，从带家人露营外放电与主动安全冗余切入` |

---

## 二、跟进任务库（SQLite `followup_tasks` 表 ↔ Notion / 飞书「跟进任务库」）

| 中文名称 | SQLite 字段名 | 规范枚举 / 格式 | 示例值 |
| --- | --- | --- | --- |
| 关联客户键 | `wxid` | 关联 `customers.wxid` | `demo_contact_001` |
| 客户 | `customer_name` | 客户称呼 | `张先生` |
| 优先级 | `priority` | `🔴 高` / `🟡 中` / `🟢 低` | `🔴 高` |
| 建议行动 | `suggested_action` | 简明动作指令（16 字以内） | `确认周末二次试驾` |
| 跟进日期 | `followup_date` | `YYYY-MM-DD` | `2026-12-14` |
| 跟进时间 | `followup_time_label` | `今天上午` / `今天下午` / `明天` / `下周一` 等 | `今天上午` |
| 状态 | `status` | `待处理` / `已完成` / `暂缓` / `已取消`；AI 仅可提交待处理和暂缓 | `待处理` |
| 来源与键 | `source` / `task_key` | `manual`、`rule`、`ai`；同客户同来源下非空键唯一 | `ai` / `test_drive:2026-12-15` |
| 人工保护 | `is_locked` | 1 = 不允许模型覆盖 | `1` |
| 参考话术 | `suggested_script` | 可直接复制微调发微信的口语化话术 | `张哥早！跟您确认下周六上午带嫂子来试乘 SU7 Max 方便吗？` |
| 判断依据 | `trigger_reason` | 关联聊天原话、朋友圈新动态或沉默天数 | `昨日提到爱人对安全性有疑虑，适合邀约夫妻同试` |

---

## 三、7 大核心视图过滤规则（本地 Web；云端按需自行建视图）

1. **今日待跟进 (`today`)**：`跟进任务库` → `status == "待处理"` 且 `followup_date == 今天`
2. **已逾期 (`overdue`)**：`跟进任务库` → `status == "待处理"` 且 `followup_date < 今天`
3. **高意向客户 (`high_intent`)**：`客户资料库` → `role == "customer"` 且 `intent_level in ["S", "A"]` 且未交付/战败
4. **7 天未联系 (`stale_7d`)**：`客户资料库` → `role == "customer"` 且 `last_contact_at <= 7天前` 且未交付/战败
5. **等待客户回复 (`awaiting_customer`)**：`客户资料库` → `role == "customer"` 且 `awaiting_reply_status == "等待客户回复"` 且未交付/战败
6. **即将试驾 (`upcoming_test_drive`)**：`客户资料库` → `role == "customer"` 且未交付/战败 且（`scheduled_test_drive_at >= 今天` 或 `test_drive_status == "已预约试驾"` 且预约日未过期）
7. **已完成 (`completed`)**：`跟进任务库` → `status == "已完成"`

## 四、承诺和运行状态

`commitments`：owner 为 `sales` 或 `customer`；content 为摘要，message_id 和 evidence 必须指向同一客户的本批原话；due_at 可空、YYYY-MM-DD 或 YYYY-MM-DD HH:MM；状态为待履行、已履行、已取消。带日期时自动关联 `rule` 提醒任务。承诺原话只保存在本地。

`workflow_runs`：每次运行有独立的 run_id，状态 running / success / partial / failed。快照记录在 SQLite 和本地 reports 目录内。客户和任务 revision 由数据库维护；Agent 不得写入 revision、云端标识或同步状态。暂缓、已取消的任务可由销售在面板中恢复。
