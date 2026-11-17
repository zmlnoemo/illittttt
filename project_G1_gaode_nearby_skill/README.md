# 周边去哪儿 · 基于高德的地点推荐 Agent Skill

> 2026 OceanBase 数据库大赛 · PowerContext 赛题「周边去哪儿：基于高德的地点推荐助手」
> 提交物：`skill/gaode/SKILL.md`（标准 Agent Skill 包）｜总分 20 分

用户用一句话描述需求（类型 + 起点 + 步行时限 + 数量 + 偏好），
Skill 引导 Agent 查询高德真实地点、计算步行路线，输出最多 3 个**可核实**的推荐。

---

## 核心发现：搜索结果不含坐标

官方 MCP Server 的 `maps_around_search` / `maps_text_search` 返回的 POI
被裁剪为 `id / name / address / typecode` —— **没有 `location`**。
而 `maps_direction_walking` 的 `origin` / `destination` 都需要坐标。

因此流程必须是三段式：

```
maps_around_search  →  maps_search_detail (取 location)  →  maps_direction_walking
```

漏掉中间一步，Agent 拿不到坐标，整个任务失败。
这条约束被写进 SKILL.md，并有单测做回归保护。

## 项目结构

```
project_G1_gaode_nearby_skill/
├── skill/gaode/SKILL.md          ← 赛题提交物
├── src/gaode_skill/
│   ├── amap_client.py            高德 API 客户端（重试/QPS/调用轨迹）
│   ├── agent.py                  需求解析 · 确定性执行器 · LLM 驱动 Agent
│   ├── evaluation.py              规则校验器 · LLM 评审 · 加权汇总
│   ├── skill_loader.py            RFC 1351 baseline 校验器
│   ├── mock_amap.py               Mock 后端（无 Key / CI）
│   ├── llm.py                     OpenAI 兼容 LLM 客户端
│   ├── dotenv.py                  .env 加载
│   ├── eval_mock.py               mock 模式评测入口
│   └── cli.py                     命令行入口
├── evals/cases.py                10 个评测用例
├── tests/                        43 个单测
├── artifacts/                    评测报告
└── docs/
    ├── PRD.md                     需求 · 设计决策 · 风险
    ├── design.md                  架构 · 模块 · 关键实现
    └── resume_and_interview.md   简历素材 · 面试预案
```

## 快速开始

```bash
pip install -r requirements.txt

# 单测（不联网）
python -m pytest tests -q

# SKILL.md 合规自查（RFC 1351 baseline）
python run.py lint --skill skill/gaode

# mock 模式端到端评测（不联网、无需 Key）
python run.py eval-mock
```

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
| `SKILL.md` 提交物 | ✅ 完成，RFC 1351 baseline 校验通过 |
| 规则校验器 + AI 评审 | ✅ 完成 |
| 单测 | ✅ 43 passed |
| mock 模式评测 | ✅ 10/10 用例规则校验满分 |
| **真实高德数据评测** | ⏳ **待补** —— 需高德 Web 服务 Key（实名认证申请） |

> 报告中 `mode: "mock"` 会明确标注，避免与真实评测分混淆。

## 相关链接

- 赛题原文：<https://oceanbase.yuque.com/org-wiki-obtech-vh7w9r/hc3pio/qp60miwsbk1mcgod>
- 官方仓库（基于 `2026-competition-ecosystem` 分支）：<https://github.com/oceanbase/powercontext>
- 高德 MCP Server：<https://github.com/devsapp/amap-maps-mcp-server>
- PowerContext RFC 1351（标准 Skill 包）：<https://powercontext.oceanbase.io/zh/rfcs/1351_standard_skill_package_lifecycle/>
