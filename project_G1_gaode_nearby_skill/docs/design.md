# 技术设计说明

## 1. 架构

```
                     ┌─────────────────────────────────────────┐
   用户自然语言 ────▶ │  SKILL.md（指令层）                     │
                     │  名称/用途/流程/输出格式/异常处理/硬性约束 │
                     └───────────────┬─────────────────────────┘
                                     │ 注入 system prompt
                                     ▼
                     ┌─────────────────────────────────────────┐
                     │  Agent 层                               │
                     │  ├ SkillAgent      —— LLM 自主决策工具调用 │
                     │  └ ReferenceExecutor —— 确定性流程基线   │
                     └───────────────┬─────────────────────────┘
                                     │ 统一工具契约（8 个工具）
                                     ▼
                     ┌─────────────────────────────────────────┐
                     │  ToolDispatcher                         │
                     │  失败不抛异常 → 返回 {"error": ...}      │
                     └───────────────┬─────────────────────────┘
                                     ▼
              ┌──────────────────────┴──────────────────────┐
              │                                             │
     ┌────────▼────────┐                        ┌───────────▼─────────┐
     │ AmapClient      │                        │ MockAmapClient     │
     │ 真实高德 Web API │                        │ 无 Key / CI        │
     └────────┬────────┘                        └─────────────────────┘
              │  调用轨迹（ToolCall[]）
              ▼
     ┌─────────────────────────────────────────┐
     │  评测层                                  │
     │  build_trace_facts → 独立复算事实        │
     │  evaluate_rules   → 真实性 40% + 需求 30%│
     │  judge_with_llm   → 合理性 20% + 清晰 10% │
     │  compute_total    → 加权 → 20 分制       │
     └─────────────────────────────────────────┘
```

## 2. 关键模块

### 2.1 `amap_client.py` — 高德 API 客户端

严格镜像官方 MCP Server 的工具契约，而非直接调高德 REST：

| MCP 工具 | 方法 | 底层接口 | 返回要点 |
|---|---|---|---|
| `maps_around_search` | `around_search` | `/v3/place/around` | POI **无坐标** |
| `maps_text_search` | `text_search` | `/v3/place/text` | POI **无坐标** |
| `maps_search_detail` | `search_detail` | `/v3/place/detail` | 含 `location` + `biz_ext` |
| `maps_direction_walking` | `direction_walking` | `/v3/direction/walking` | `route.paths[]` |
| `maps_bicycling` | `direction_bicycling` | `/v4/direction/bicycling` | **`data.paths[]`** |
| `maps_direction_driving` | `direction_driving` | `/v3/direction/driving` | `route.paths[]` |
| `maps_direction_transit_integrated` | `direction_transit` | `/v3/direction/transit/integrated` | `route.transits[]` |
| `maps_geo` | `geo` | `/v3/geocode/geo` | `"经度,纬度"` |

**归一化层**：四种路径规划接口的返回结构互不相同（`route.paths` / `data.paths` /
`route.transits`），`_normalize_route(mode, payload)` 统一成
`RouteResult{distance(米), duration(秒), segments}`，上层只面对一种数据结构。

> 注意：评测器里的 `_extract_route` **故意不复用**本层——校验必须站在被校验对象的对面，
> 复用实现等于用同一份代码生成数据和校验数据，逻辑错了会一起错。

工程细节：

- **错误分级**：`status != "1"` 属业务错误（如 `INVALID_USER_KEY`、`OVER_LIMIT`），
  **不重试**；网络异常才重试（3 次，指数退避）。
- **QPS 保护**：相邻调用最小间隔 150ms。
- **调用轨迹**：每次调用记录 `tool / params / ok / result / error / elapsed_ms`，
  这是评测复算的唯一数据源。
- **坐标格式**：统一 `经度,纬度`，GCJ-02。

### 2.2 `agent.py` — 解析、执行、渲染

**需求解析**（`parse_request`）用正则抽取约束：

| 要素 | 正则 | 默认值 |
|---|---|---|
| 坐标 | `(\d{2,3}\.\d{3,6})\s*[,，]\s*(\d{2,3}\.\d{3,6})` | — |
| 时限 | `(\d+)\s*分钟` / `半小时` / `(\d+)\s*小时` | 15 分钟 |
| 数量 | `(?:推荐\|最多\|前\|只要\|要)\s*(\d+)\s*(?:家\|个\|条)` | 3 |
| 类型 | 类别别名表 → typecode 前缀 | 需澄清 |

**半径换算**（`radius_for`）：`minutes × 速度 × 绕路系数`，钳制在 `[200, 8000]`。

| 方式 | 速度(米/分) | 绕路系数 | 15 分钟 → 半径 |
|---|---|---|---|
| 步行 | 80 | 1.4 | 1680 米 |
| 骑行 | 250 | 1.3 | 4875 米 |
| 驾车 | 400 | 1.5 | 9000 米（钳制） |
| 公共交通 | 250 | 1.6 | 6000 米 |

上限 8000 米必须**高于各方式的自然半径**，否则不同方式会被压成同一个半径、失去区分度
（实现中踩过的坑：初版上限 3000 米导致骑车/驾车半径被压平）。

**ReferenceExecutor** 是确定性基线，与 `SkillAgent` 共用同一工具层，
因此两者的调用轨迹可直接 diff——用来区分「模型跑偏」与「流程本身有缺陷」。

### 2.3 `evaluation.py` — 评测

**轨迹复算**（`build_trace_facts`）从调用记录重建：

```python
facts.pois[poi_id]      # 搜索阶段拿到的 POI
facts.details[poi_id]   # 详情阶段拿到的坐标
facts.walks[poi_id]     # {distance, duration}，用 destination 坐标反查 POI id
```

**规则校验**（`evaluate_rules`）逐条打勾并汇总为两个 0–1 分：

真实性（`authentic_*`）：
1. 地点真实性 —— 回答中的名称能在轨迹 POI 里找到（归一化括号/空格后匹配）
2. 路径数据一致性 —— 距离误差 ≤ max(50m, 15%)，时间误差 ≤ 2 分钟
   （标签随出行方式变化：步行/骑行/驾车/公共交通）
3. 未编造无依据信息 —— 扫描「安静/人均/评分/排队」等断言

需求满足（`requirement_*`）：
1. 出行时间上限（硬性，容差 ±1 分钟）
2. 推荐数量 ≤ 用户上限
3. 类型匹配（typecode 前缀）
4. **出行方式与路径规划接口匹配** —— 用户显式指定方式时，轨迹里必须出现对应工具
5. 偏好排序一致性（耗时升序）
5. 数量不足时是否如实说明

**AI 评审**（`judge_with_llm`）用 JSON schema 约束输出，读四类材料：
用户需求、工具调用结果、规则校验结果、助手回答。

**加权**（`compute_total`）：`0.4×真实性 + 0.3×需求 + 0.2×合理性 + 0.1×清晰`，×20 分制。

### 2.4 `skill_loader.py` — RFC 1351 校验

| 规则 | 校验点 |
|---|---|
| 入口文件 | 包根必须存在 UTF-8 `SKILL.md` |
| frontmatter | 必须以 `---` 开头并闭合，YAML 合法且为映射 |
| `name` | 必填、1–64 字符、`^[a-z0-9]+(-[a-z0-9]+)*$`、**必须等于目录名** |
| `description` | 必填、非空、≤ 1024 字符 |
| 正文 | 不得为空 |
| 可选字段 | `license` / `compatibility` / `metadata` / `allowed-tools` 原样保留 |

## 3. 为什么用「两层执行器」

| | ReferenceExecutor | SkillAgent |
|---|---|---|
| 决策方式 | 硬编码流程 | LLM 读 SKILL.md 自主决策 |
| 用途 | 回归基线、CI、定位流程缺陷 | 贴近评测平台真实行为 |
| 工具层 | 相同 | 相同 |

两者调用轨迹同构，是本项目能做「模型能力 vs 指令质量」对照分析的基础。

## 4. SKILL.md 的写法要点

Skill 是一种**给模型的提示词**，不是给人看的文档。因此：

1. **先讲工具返回结构，再讲流程**——模型必须先知道「搜索结果没有坐标」，
   否则它会按直觉直接拿 POI 去算路线。
2. **用表格而不是散文**表达约束——`typecode` 对照表、异常处理表，
   都是模型最容易准确遵循的形式。
3. **硬性约束单独成节**——「只能用自己的工具数据」「出行时间必须来自所选方式的路线查询」
   「宁可少推，不可编造」「方式必须对齐」，用祈使句 + 加粗反复强调。
4. **给出正反例**——末尾的「示例输入 / 期望行为」三例，分别演示步行正常路径、
   骑行路径（强调用 `maps_bicycling` 与 `data.paths`）、以及
   「安静程度未核实」的诚实写法。

## 5. 本地运行

```bash
# 安装依赖
pip install -r requirements.txt

# 单元测试（不联网）
python -m pytest tests -q

# SKILL.md 合规自查
python run.py lint --skill skill/gaode

# mock 模式端到端评测（不联网，无需 Key）
python run.py eval-mock

# 真实评测（需要高德 Key + 可达 LLM）
export AMAP_MAPS_API_KEY=xxx
export LLM_API_KEY=xxx
python run.py eval --executor llm --model qwen-max \
    --base-url https://dashscope.aliyuncs.com/compatible-mode/v1
```

## 6. 环境变量

| 变量 | 必需 | 说明 |
|---|---|---|
| `AMAP_MAPS_API_KEY` | 真实评测必需 | 高德 **Web 服务** 类型 Key |
| `LLM_API_KEY` | `--executor llm` 必需 | OpenAI 兼容平台 Key |
| `--base-url` | — | OpenAI 兼容端点（DashScope / DeepSeek / Moonshot / 智谱） |
| `--model` | — | 执行模型；`--judge-model` 指定评审模型 |

> 高德 Key 需在 [高德开放平台控制台](https://console.amap.com/dev/key/app)
> 注册并完成个人实名认证后创建，平台选择「Web 服务」。
> 个人认证日配额 5000 次/接口，足够跑完整用例集。
