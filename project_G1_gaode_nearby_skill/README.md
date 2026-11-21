# 周边去哪儿 · 基于高德的地点推荐 Agent Skill

> 2026 OceanBase 数据库大赛 · PowerContext 赛题「周边去哪儿：基于高德的地点推荐助手」
> 提交物：`skill/gaode/SKILL.md`（标准 Agent Skill 包）｜总分 20 分

用户用一句话描述需求（类型 + 起点 + 出行方式 + 时限 + 数量 + 偏好），
Skill 引导 Agent 查询高德真实地点、按指定方式计算路径，输出最多 3 个**可核实**的推荐。

---

## 核心发现 ①：搜索结果不含坐标

官方 MCP Server 的 `maps_around_search` / `maps_text_search` 返回的 POI
被裁剪为 `id / name / address / typecode` —— **没有 `location`**。
而路径规划接口的 `origin` / `destination` 都需要坐标。

> 实测：原始高德 API 返回 **25 个字段**，经 MCP 只剩 **5 个**。

因此流程必须是三段式：

```
maps_around_search  →  maps_search_detail (取 location)  →  路径规划接口
```

漏掉中间一步，Agent 拿不到坐标，整个任务失败。
这条约束被写进 SKILL.md，并有单测做回归保护。

## 核心发现 ②：四个路径规划接口的返回结构互不相同

| 出行方式 | 工具 | 结果位置 | 距离 | 耗时 |
|---|---|---|---|---|
| 步行 | `maps_direction_walking` | `route.paths[0]` | `distance` | `duration` |
| 驾车 | `maps_direction_driving` | `route.paths[0]` | `distance` | `duration` |
| 骑行 | `maps_bicycling` | **`data.paths[0]`** | `distance` | `duration` |
| 公共交通 | `maps_direction_transit_integrated` | `route.transits[0]` | `route.distance` | `transit.duration` |

按一个接口的形状去写另外三个，是最典型的静默 bug——只测步行时永远通。
客户端用 `_normalize_route` 统一成 `RouteResult{distance, duration, segments}`。

## 核心判断：步行是默认值，不是产品假设

赛题示例里的「步行 15 分钟」是**一个样例**。本项目把出行方式独立为一项约束：

- 用户显式指定（步行/骑车/开车/公交）→ 采用指定方式；
- 未指定 → 默认步行，**并在回答中让用户知道这个假设**。

这一个抽象让方式扇出到三个决策点：**选哪个接口**、**读哪个字段**、
**半径换算系数取多少**，因此四种方式是「一张映射表」而非「四套代码」。

## 核心工程：并发让 99 秒变 25 秒

候选的「查详情」和「规划路线」两轮调用彼此独立，可并发执行：

| | 串行 | 并发 |
|---|---|---|
| 端到端耗时 | 98.89s | **24.84s（3.98x）** |
| 成功率 | 100% | 100% |
| 结果一致性 | — | **逐条一致** |

三道约束保证既快又不被限流：信号量（限制在途数）+ 令牌桶（限制发起速率）
+ QPS 错误重试（`10021` 退避）。

> **参数扫描的结论更有价值**：并发度 6 → 12，耗时纹丝不动 ——
> **瓶颈是高德的 3 QPS 配额，不是本机线程数。**
> 详见 [`docs/amap_mcp_capabilities.md`](docs/amap_mcp_capabilities.md) §9。

## 项目结构

```
project_G1_gaode_nearby_skill/
├── skill/gaode/                  ← 赛题提交物（标准 Skill 包）
│   ├── SKILL.md                  主指令（入口 · 总览 · 硬约束）
│   └── references/
│       ├── transport-modes.md    方式 ↔ 接口 ↔ 返回结构 ↔ 速度系数
│       └── typecodes.md          类别 → typecode 前缀对照
├── src/gaode_skill/
│   ├── amap_client.py            高德 API 客户端（重试/QPS/调用轨迹）
│   ├── agent.py                  需求解析 · 确定性执行器 · LLM 驱动 Agent
│   ├── evaluation.py              规则校验器 · LLM 评审 · 加权汇总
│   ├── skill_loader.py            RFC 1351 baseline 校验器
│   ├── skill_lint.py              Skill 写作规范检查器（best practices 自动化）
│   ├── mock_amap.py               Mock 后端（无 Key / CI）
│   ├── llm.py                     OpenAI 兼容 LLM 客户端
│   ├── dotenv.py                  .env 加载
│   ├── eval_mock.py               mock 模式评测入口
│   ├── eval_baseline.py           with-skill vs baseline 对比评测
│   └── cli.py                     命令行入口
├── evals/cases.py                16 个评测用例
├── tests/                        152 个单测
├── artifacts/                    评测报告 + 性能实测数据
└── docs/
    ├── project_intro_and_interview.md  ★★★ 总文档（项目详解 + 产品经理面试准备手册）
    ├── project_review.md         ★★★ 项目复盘（背景→痛点→需求→方案→开发→复盘→迭代）
    ├── skill_framework.md        ★★★ Skill 设计框架总览（触发/输入/内部逻辑/输出/校验/兜底）
    ├── PRD.md                     需求 · 设计决策 · 风险
    ├── design.md                  架构 · 模块 · 关键实现
    ├── how_to_write_skill.md      ★ 如何写好一个 Agent Skill（方法论）
    ├── eval_dataset.md            ★ 评测集设计文档（16 用例 + 16 检查项 + 覆盖度分析）
    ├── amap_mcp_capabilities.md    ★ 高德 MCP 能力实测报告（12 工具 + 真实 API 字段 + 性能）
    ├── product_logic.md           产品逻辑推演（出发点 → 框架 → 逆向 → 实现 → 度量）
    ├── resume_project.md           ★ 简历正文（AI PM 项目经历标准写法）
    ├── resume_two_tracks.md       ★ 简历双线呈现（怎么设计 + 怎么评估）
    ├── interview_ai_agent.md      ★ AI Agent 岗面经逐题准备（20 题）
    ├── interview_prep.md          技术理解深化（原理层 + 决策卡 + 自测清单）
    └── resume_and_interview.md   简历素材 · 面试预案
```

## 快速开始

```bash
pip install -r requirements.txt

# 单测（不联网）
python -m pytest tests -q

# SKILL.md 自查：RFC 1351 baseline + 写作规范质量检查
python run.py lint --skill skill/gaode

# mock 模式端到端评测（不联网、无需 Key）
python run.py eval-mock

# with-skill vs baseline 对比（证明 Skill 的净贡献）
python run.py eval-baseline
```

### CI

GitHub Actions 配置在仓库根目录 `.github/workflows/ci.yml`，
每次 push / PR 自动执行上述四步（单测 → Skill 规范检查 → 14 用例回归 → baseline 对照）。

> **为什么能进 CI**：评测器分两层 —— **规则校验层是纯函数、无模型与网络依赖**，
> 高德接口用 Mock 后端替代，因此整套回归在无 Key、无网络的环境里可跑通。
> LLM 评审层依赖模型 key，不进 CI（需要时本地跑 `python run.py eval`）。

### 接真实数据

```bash
cp .env.example .env
# 填入 AMAP_MAPS_API_KEY（高德 Web 服务 Key）与 LLM_API_KEY

python run.py eval --executor llm \
    --model qwen-max \
    --base-url https://dashscope.aliyuncs.com/compatible-mode/v1
```

> 高德 Key 需在 [高德开放平台控制台](https://console.amap.com/dev/key/app)
> 注册并完成个人实名认证后创建，平台选择「Web 服务」。

## 评测设计

对齐官方 4 维度权重，并把官方评测方法**反向实现**为本地评测器：

| 维度 | 权重 | 实现 |
|------|------|------|
| 数据真实性 | 40% | 从工具调用轨迹独立复算 POI 与路线，核对名称/距离/时间；扫描无依据属性断言 |
| 需求满足 | 30% | 数量上限、类型匹配、步行时限硬约束、排序一致性、数量不足说明 |
| 推荐合理性 | 20% | LLM 评审：依据是否充分、异常处理是否得当 |
| 表达清晰度 | 10% | LLM 评审：是否简洁可决策 |

**规则校验是纯函数、无模型依赖、可进 CI**——硬性约束（时间上限、数量上限、
类型匹配）全部下沉到规则层，不交给模型判定。

## 当前状态

| 项 | 状态 |
|---|---|
| `SKILL.md` 提交物 | ✅ 完成，RFC 1351 baseline + 写作规范检查零 error 零 warning |
| 渐进式披露分层 | ✅ 正文 + `references/`（typecode 对照、方式对照） |
| 规则校验器 + AI 评审 | ✅ 完成 |
| with-skill vs baseline 对比 | ✅ 16 用例，Skill 平均 **+2.97/20**，14/16 用例严格更优、2 例持平、0 例更差 |
| 单测 | ✅ **152 passed**（含 16 项并发不变式回归） |
| mock 模式评测 | ✅ 16/16 用例规则校验满分 |
| **真实高德数据实测** | ✅ **已完成** —— 12 工具逐字段核对 + 3 类意图验证 + 性能 A/B（3.98x） |
| 真实数据跑全部 16 用例 | ⏳ 待补（每次 21 次 API 调用，成本高） |

> 报告中 `mode: "mock"` 会明确标注，避免与真实评测分混淆。
>
> **已知盲区**：B1/B2（工具失败、类型不服用例）、B8（QPS 限流场景进 CI）
> 尚未补齐 —— 详见 [`docs/project_review.md`](docs/project_review.md) §6.4 与 §7.2。

## 相关文档

| 文档 | 内容 |
|---|---|
| **[`docs/project_intro_and_interview.md`](docs/project_intro_and_interview.md)** | **★ 总文档** —— 项目详细介绍（数字口径全标注）+ **产品经理面试准备手册**（高频问题 + 应答 + 三条红线） |
| **[`docs/resume_project.md`](docs/resume_project.md)** | **★ 简历正文（推荐直接用）** —— AI PM 项目经历标准写法：场景/方案取舍/评测/兜底/结果+边界 |
| **[`docs/resume_two_part.md`](docs/resume_two_part.md)** | 简历素材库（设计+评测两段）—— 指标逐项说明 + 追问预案 |
| **[`docs/skill_framework.md`](docs/skill_framework.md)** | **★ Skill 设计框架总览** —— 触发条件 / 输入 / 内部逻辑 / 输出 / 校验 / 兜底 |
| **[`docs/project_review.md`](docs/project_review.md)** | **★ 项目复盘** —— 背景→痛点→需求→方案→开发→复盘→迭代 |
| [`docs/PRD.md`](docs/PRD.md) | 需求 · 设计决策 D1–D10 · 风险表 |
| [`docs/design.md`](docs/design.md) | 架构 · 模块职责 · 关键实现 |
| [`docs/eval_dataset.md`](docs/eval_dataset.md) | 16 用例 + 16 检查项 + **覆盖度分析（8 个已知盲区）** |
| [`docs/amap_mcp_capabilities.md`](docs/amap_mcp_capabilities.md) | 高德 MCP 12 工具逐字段实测 + 性能实测 |

## 相关链接

- 赛题原文：<https://oceanbase.yuque.com/org-wiki-obtech-vh7w9r/hc3pio/qp60miwsbk1mcgod>
- 官方仓库（基于 `2026-competition-ecosystem` 分支）：<https://github.com/oceanbase/powercontext>
- 高德 MCP Server：<https://github.com/devsapp/amap-maps-mcp-server>
- PowerContext RFC 1351（标准 Skill 包）：<https://powercontext.oceanbase.io/zh/rfcs/1351_standard_skill_package_lifecycle/>
