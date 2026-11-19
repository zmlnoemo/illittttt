# 怎么写好一个 Agent Skill

> 这份文档总结的是**可复用的方法论**，不是某一个项目的说明书。
> 规范来源：Anthropic 官方 Skill 文档与 best practices、agentskills.io 规范、
> Anthropic 官方 `skill-creator` Skill 的写法、PowerContext RFC 1351（赛题本地标准）。
>
> 最后有一节把本项目（`skill/gaode/SKILL.md`）逐条对照，方便看「理论 → 落地」。

---

## 0. 一句话理解 Skill 是什么

> **Skill = 给模型看的一份指令 + 一组可按需加载的资源。**

它不是代码，也不是普通的 prompt。它是一份**有结构约束的规格文档**，
产物形态是「能力包」而不是「程序」。

理解这个定义，就理解了为什么写 Skill 和写 prompt 不一样：

| | 普通 prompt | Skill |
|---|---|---|
| 生命周期 | 一次性粘贴 | 放进目录，被宿主按需加载 |
| 触发 | 你手动贴 | 靠 `description` **自动匹配** |
| 体量 | 无限长也行 | 有预算（渐进式披露） |
| 结构 | 自由 | frontmatter schema 强约束 |
| 版本 | 复制粘贴 | 包快照 + digest + 发布流程 |

**一句话记住两条铁律**：

1. `description` 决定**会不会被用**；
2. `SKILL.md` 正文决定**用得对不对**。

---

## 1. 第一层：`description` —— 决定 Skill 会不会被触发

### 1.1 机制

Agent 启动时**只加载所有 Skill 的 `name` + `description`**（每个约 100 token）。
模型只根据这段文字判断「这个任务要不要用这个 Skill」。
匹配上了，才把整个 `SKILL.md` 读进上下文。

> 这意味着：**`description` 写不好，Skill 正文写得再好也是零分。**

### 1.2 硬约束

| 字段 | 要求 |
|---|---|
| `name` | ≤ 64 字符，小写字母/数字/单个连字符，**必须与目录名一致** |
| `description` | 1–1024 字符，非空 |
| `license` | 可选 |
| `compatibility` | 可选，≤ 500 字符（如「需要 python3」「需要网络访问」） |
| `metadata` | 可选，任意 key-value |
| `allowed-tools` | 可选，实验性 |

未知的顶层字段会被忽略（前向兼容），但字段名大小写写错会导致 **Skill 加载失败**。

### 1.3 怎么写好 description

官方和 skill-creator 反复强调的四点：

**① 用第三人称 + 祈使句**

```yaml
# ✅ 好
description: Extracts text and tables from PDF files, fills forms, and merges documents.
            Use when working with PDF files or when the user mentions PDFs, forms, or extraction.

# ❌ 差
description: I can help you process PDF files.
description: You can use this to process PDF files.
```

description 被注入的是 **system prompt**。人称不一致会让模型在「这是一段对话」和
「这是一条给 agent 的指令」之间摇摆。

**② 写清「什么」+「什么时候用」两件事**

```yaml
# ❌ 太泛，无法触发
description: Helps with location queries.

# ✅ 有触发词、有场景
description: 基于高德开放平台查询附近真实地点并给出可核实的出行建议。
            当用户询问「附近有什么」「周边XX」「走过去要多久」「骑车能不能到」
            或要求基于当前位置推荐餐厅/咖啡馆/药店/公园时使用。
```

**③ 要「pushy」——官方明确说 Claude 有 undertrigger 倾向**

skill-creator 的原话是：把 description 写得**有点推销**，明确列出适用场景，
**包括用户没有直接说出领域关键词的情况**。

```yaml
# ✅ pushy 写法
description: 如何为幻灯片和演示文稿应用 Acme Corp 品牌规范（官方颜色、字体、logo 用法）。
            当用户提及幻灯片、演示、品牌规范、主题定制、演示模板，
            或任何需要产出符合品牌规范的材料时，都应使用本技能——
            即使用户没有明确说出「品牌规范」这几个字。

# ❌ 过于谦逊
description: 如何为幻灯片应用品牌规范。
```

**④ 聚焦用户意图，而不是内部机制**

模型是拿用户的话去匹配 description 的，不是拿你的实现细节去匹配。

```yaml
# ❌ 讲实现
description: 基于 typecode 前缀和半径换算系数调用高德 MCP 工具链

# ✅ 讲意图
description: 查询用户当前位置附近真实存在的地点，并按步行/骑行/驾车时间筛选推荐
```

### 1.4 一个高频错误：把触发信息放进正文

**所有「什么时候用」的信息都必须在 `description` 里。**
正文是 Skill 激活**之后**才读的，那时模型已经决定用了。

如果触发条件只写在正文，模型在选择阶段看不到它 → 不会触发 → 正文白写。

---

## 2. 第二层：`SKILL.md` 正文 —— 决定用得对不对

### 2.1 预算

| 层级 | 内容 | 预算 | 何时加载 |
|---|---|---|---|
| L1 元数据 | `name` + `description` | ~100 token/skill | 始终 |
| L2 正文 | `SKILL.md` body | **< 5000 token / < 500 行** | Skill 被激活时 |
| L3 资源 | `references/` `scripts/` `assets/` | 无上限 | 按需 |

### 2.2 渐进式披露（Progressive Disclosure）

> **每一次你想往正文里加东西，就问一句：这条内容是「大多数激活都要用」还是「只有部分激活才用」？**
> 只有后者 → 它属于 L3。

组织方式：

```
my-skill/
├── SKILL.md              # L2：入口与总览
├── references/           # L3：按需读取的文档
│   ├── api-reference.md
│   └── category-tables.md
├── assets/               # L3：用于输出的模板/资源
│   └── report-template.md
└── scripts/              # L3：可执行的确定性代码
    └── validate.py
```

**关键规则：引用只能一层深。**

```
✅ SKILL.md → references/api.md
❌ SKILL.md → references/overview.md → references/api.md
```

原因：Claude 遇到嵌套引用时，可能会用 `head -100` 之类的方式**预览**
而不是完整读取，导致信息不全。保持一层深，它就会完整读。

**每个资源文件要「一件事一件事做」**，并且在 `SKILL.md` 里**指明在��一步用它**：

```markdown
第 3 步：按用户类别查 typecode 对照表 → 读 `references/typecodes.md`
```

而不是笼统地写「更多参考见 references/」。

### 2.3 自由度的三档（这是最被低估的一条）

> **指令的具体程度，应该匹配任务的脆弱程度。**

| 自由度 | 何时用 | 形态 |
|---|---|---|
| **高** | 有多种合理做法；决策依赖上下文；靠启发式 | 文字步骤 + 判断准则 |
| **中** | 有推荐做法但允许变体；配置影响行为 | 伪代码 / 带参数的脚本 |
| **低** | 一致性是硬要求；顺序固定；错了代价高 | 确定性脚本 |

**高自由度示例**（代码审查）：

```markdown
## 代码审查流程
1. 分析代码结构和组织方式
2. 检查潜在 bug 和边界情况
3. 建议可读性和可维护性改进
4. 验证是否符合项目约定
```

**低自由度示例**（格式必须严格一致）：

```markdown
## 报告结构
必须使用以下模板，一字不改：
# [标题]
## 执行摘要
## 关键发现
## 建议
```

**怎么判断用哪档？问「写错了会怎样」**：

- 写错了只是风格不好 → 高自由度
- 写错了答案不可用/不可核验 → 低自由度，**上脚本**

> 这一条直接对应本项目的做法：**距离/时间的取值路径是低自由度**（四种接口三种结构，
> 写错就静默失真），所以用代码归一化；而「推荐理由怎么写」是高自由度，留给模型。

### 2.4 写作风格：解释「为什么」，而不是堆「必须」

skill-creator 有一条很具体的建议：

> **尽量解释模型为什么某件事重要，而不是用生硬的 MUST 来堆砌。**
> 用「理论化」的写法，让技能通用一些，不要窄化到具体例子。

对比：

```markdown
# ❌ 生硬堆砌
必须只使用工具返回的数据。必须不得编造。必须遵守时间上限。

# ✅ 解释为什么
评测会拿工具调用记录逐条核对答案，因此答案里的每个数字都必须能在记录中找到：
凭常识补一个「步行 8 分钟」和真实的 13 分钟，在评分上是同等的错误——
它们都让答案不可核验。所以宁可少推几个地点，也不要给没有工具支撑的数字。
```

后者传达了**决策依据**，模型在遇到规范没有覆盖的情况时能自己推出正确行为；
前者只能靠模型死记，且一遇到边界就失效。

**另一个要点：解释「为什么重要」比列禁令更能覆盖未列举的情况。**

### 2.5 表格优于散文

模型对结构化表格的遵循度显著高于自然语言段落。适合表格化的东西：

- 枚举值 ↔ 取值的映射（类别 → typecode、方式 → 工具名）
- 条件 ↔ 动作（异常场景 → 处理方式）
- 参数 ↔ 约束（字段 → 单位/范围）

> 本项目里 typecode 对照表、方式—接口—速度对照表、异常处理表都是表格，
> 正文 61 行是表格（约占 21%），这是刻意的。

### 2.6 例子要成对

**示例 1（Input → Output）** 是最有效的格式之一。

关键是例子要覆盖**边界与失败**，不只是顺利路径：

- 正常路径
- 边界（结果不足、信息缺失）
- 失败（接口报错、输入不完整）

### 2.7 常用正文骨架

```markdown
---
name: xxx
description: ...
---

# 标题（一句话说清这个 Skill 解决什么）

## 何时使用 / 何时不用

## 快速开始（最短可跑路径）

## 关键约束（为什么重要）
- 规则 + 理由

## 分步流程
1. …（每步指明用哪个工具/资源）

## 输出格式
（模板）

## 边界与异常
| 情况 | 处理 | 为什么 |

## 参考示例
```

---

## 3. 第三层：评测 —— Skill 质量的唯一真相

**这是官方 best practices 里放得最重的一条：**

> **在写大量文档之前先建评测。**
> 这样才能保证 Skill 解决的是真实问题，而不是记录你想象出来的需求。

### 3.1 评测驱动的开发循环

```
1. 识别差距    先不带 Skill 跑一遍，记录具体的失败/缺失上下文
2. 建评测      针对这些差距造 2–3 个场景
3. 定基线      测出不带 Skill 时的表现
4. 写最小指令  只写够用、能通过评测的内容
5. 迭代        跑评测 → 对比基线 → 精修
```

> 「先不带 Skill 跑一遍」这一步很多人跳过，但它是**唯一能告诉你
> Skill 到底解决了什么**的方法。没有基线，就无法证明 Skill 有价值。

### 3.2 评测结构

官方给的 JSON 形态：

```json
{
  "skills": ["pdf-processing"],
  "query": "Extract all text from this PDF file and save it to output.txt",
  "files": ["test-files/document.pdf"],
  "expected_behavior": [
    "Successfully reads the PDF file using an appropriate PDF processing library",
    "Extracts text content from all pages without missing any pages",
    "Saves the extracted text to a file named output.txt"
  ]
}
```

`expected_behavior` 应该是**可客观核验的行为**，不是「答案好不好」。

### 3.3 with-skill vs baseline 必须同轮跑

skill-creator 特别强调：每个用例**同时**跑「带 Skill」和「不带 Skill」两组，
不要先跑完带 Skill 的再回头跑基线。同时跑完，避免上下文/时间窗口差异干扰对比。

基线的定义：
- 新建 Skill → 基线是**完全不带 Skill**
- 改进已有 Skill → 基线是**改动前的快照**

### 3.4 断言要能自动判定

> 「能用脚本判的断言，就写脚本跑，别靠肉眼看。」

断言命名要可读——因为它会显示在 benchmark 视图里，
别人扫一眼就该知道这条在查什么。

### 3.5 指标与人工评审

- **自动断言** → 通过率（可对比、可回归）
- **人工评审** → 定性质量（适合「表达是否清晰」这类语义判断）
- **token / 耗时** → 成本与效率

**分析产出时要额外看三件事**（官方 analyst pass 的要求）：

1. 恒过断言（无论有没有 Skill 都过）→ 无区分度，应删
2. 高方差用例 → 可能不稳定
3. token/耗时权衡

---

## 4. 常见反模式

| 反模式 | 后果 | 正确做法 |
|---|---|---|
| description 只写「做什么」不写「何时用」 | 触发不到 | 写清触发词与场景 |
| description 用第一人称/第二人称 | 触发不稳定 | 第三人称 + 祈使句 |
| 触发条件写在正文里 | 选择阶段看不到 → 不触发 | 全部挪进 description |
| 正文超过 500 行 | 挤占上下文 | 拆到 `references/` |
| 嵌套引用（SKILL.md → A → B） | 可能被预览式读取，信息不全 | 只允许一层深 |
| 资源文件「一件事做多种」 | 模型不知道何时读哪部分 | 一个文件一个主题 |
| 全篇 MUST 堆砌 | 边界情况失效 | 解释为什么重要 |
| 只写顺利路径 | 边界行为不可控 | 正反例成对 |
| 没有基线对比 | 无法证明 Skill 的价值 | with-skill vs baseline |
| 断言靠肉眼 | 不可回归 | 能脚本化就脚本化 |
| 高脆弱度任务用文字指令 | 静默出错 | 上脚本（低自由度） |

---

## 5. 一份可复用的检查清单

写完 SKILL.md 后逐条过：

**元数据**
- [ ] `name` 与目录名一致，小写连字符，≤ 64 字符
- [ ] `description` 1–1024 字符，第三人称
- [ ] `description` 同时说明「做什么」和「何时用」
- [ ] `description` 包含用户会说的**触发词**
- [ ] `description` 有点 pushy（覆盖用户不直说领域名的场景）

**结构**
- [ ] 正文 < 500 行 / < 5000 token
- [ ] 只有「部分激活才用」的内容在 `references/`、`scripts/`、`assets/`
- [ ] 每个资源文件只做一件事
- [ ] 引用只有一层深
- [ ] `SKILL.md` 里指明了每个资源在**哪一步**用

**内容**
- [ ] 有「何时使用 / 何时不用」
- [ ] 关键约束**解释了为什么**，而不是只列禁令
- [ ] 枚举/映射/条件用表格表达
- [ ] 有 Input → Output 格式的例子
- [ ] 例子覆盖边界与失败，不只有顺利路径
- [ ] 脆弱/一致性要求高的环节用脚本或严格模板

**评测**
- [ ] 有不带 Skill 的基线
- [ ] 有 2–3 个针对性场景
- [ ] with-skill 与 baseline 同轮跑
- [ ] 断言可自动判定、命名可读
- [ ] 检查过恒过断言与高方差用例

---

## 6. 本项目对照检查

用上面的规范审计 `skill/gaode/SKILL.md`：

| 项 | 规范要求 | 本项目现状 | 结论 |
|---|---|---|---|
| `name` | ≤64、小写连字符、= 目录名 | `gaode` = 目录名 `gaode` | ✅ |
| `description` | 1–1024 字符 | 215 字符 | ✅ |
| description 写法 | 第三人称 + 含触发词 | 第三人称，含「附近/周边/就近/步行可达」等触发词 | ✅ |
| description pushy | 明确列出适用场景 | 已列出触发词与示例句 | ⚠️ 可更 pushy |
| 正文行数 | < 500 行 | 289 行 | ✅ |
| 正文 token | < 5000 | 约 2688 | ✅ |
| 结构分层 | L2/L3 分离 | 全在 SKILL.md，未拆 `references/` | ⚠️ 未达渐进式披露最佳实践 |
| 引用深度 | 一层深 | 无引用 | ✅ |
| 表格化 | 枚举/映射用表格 | 61 行表格（21%）：typecode / 方式 / 异常 | ✅ |
| 自由度分档 | 脆弱环节上脚本 | 客户端归一化 + 评测器独立复算 | ✅ |
| 写作风格 | 解释为什么 | 部分做到了（「宁可少推，不可编造」有理由） | ⚠️ 可加强 |
| 例子 | Input → Output，覆盖边界 | 3 例：步行 / 骑行 / 未核实属性 | ✅ |
| 评测基线 | with vs without | mock 模式有规则校验，但**无 with-skill vs baseline 对比** | ❌ 缺口 |
| 断言可判定 | 脚本化 | 规则校验全部脚本化 | ✅ |

### 本项目的三个明确缺口

1. **没有渐进式披露分层**。`typecode` 对照表、方式对照表、四种接口的返回结构表
   都属于「部分激活才用」——只在用户问对应类别/方式时才需要。
   按规范应拆到 `references/`，SKILL.md 只留指针。
   （但对**赛题提交物**而言，评审是人工通读全文，单文件反而更好读——
   这是赛题场景与通用 Agent 宿主的取舍，需说明。）

2. **缺少 with-skill vs baseline 对比**。当前 mock 评测只测「带 Skill 的确定性执行器」，
   没有测「不带 Skill 的裸模型」。官方 best practice 明确要求这个对比，
   它是证明 Skill 有价值的唯一硬证据。

3. **description 不够 pushy**。可以补一句「即使用户没有明说『高德』或『地图』也应使用」。

---

## 7. 参考

- Anthropic · [Skill authoring best practices](https://platform.claude.com/docs/en/agents-and-tools/agent-skills/best-practices)
- Anthropic · [Create custom skills](https://claude.com/docs/skills/how-to)
- Anthropic · [The Complete Guide to Building Skills for Claude](https://resources.anthropic.com/hubfs/The-Complete-Guide-to-Building-Skill-for-Claude.pdf)
- Anthropic · [skill-creator](https://github.com/anthropics/skills/blob/main/skills/skill-creator/SKILL.md)（官方示范写法）
- [agentskills.io · Specification](https://agentskills.io/specification)
- [Microsoft Learn · Agent Skills](https://learn.microsoft.com/en-us/agent-framework/agents/skills)
- [Cloudflare · Agent Skills](https://developers.cloudflare.com/agents/concepts/agent-skills/)
- [agentskills · optimizing-descriptions](https://github.com/agentskills/agentskills/blob/main/docs/skill-creation/optimizing-descriptions.mdx)
- PowerContext · [RFC 1351 标准 Skill 包生命周期](https://powercontext.oceanbase.io/zh/rfcs/1351_standard_skill_package_lifecycle/)
