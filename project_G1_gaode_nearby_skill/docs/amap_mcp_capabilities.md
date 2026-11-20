# 高德 MCP Server 能力实测报告

> **实测时间**：2026-11-20
> **验证方式**：① 下载官方 MCP Server 源码逐行对照；② 用真实高德 API Key 实跑 14 组请求，
> 记录每个接口的实际返回字段与结构。
> **结论**：所有字段结论均来自真实响应，非文档推断。

---

## 0. 官方 MCP Server 到底提供什么

**包名**：`@amap/amap-maps-mcp-server`（版本 0.0.8）
**底层**：直连 `https://restapi.amap.com`，不是 SDK 封装。

### 12 个工具全表

| # | 工具 | 底层接口 | 本项目是否使用 |
|---|---|---|---|
| 1 | `maps_regeocode` | `/v3/geocode/regeo` | ✅ 已实现 |
| 2 | `maps_geo` | `/v3/geocode/geo` | ✅ 已实现 |
| 3 | `maps_ip_location` | IP 定位 | ❌ 未用 |
| 4 | `maps_weather` | 天气查询 | ❌ 未用 |
| 5 | `maps_bicycling` | `/v4/direction/bicycling` | ✅ 已实现 |
| 6 | `maps_direction_walking` | `/v3/direction/walking` | ✅ 已实现 |
| 7 | `maps_direction_driving` | `/v3/direction/driving` | ✅ 已实现 |
| 8 | `maps_direction_transit_integrated` | `/v3/direction/transit/integrated` | ✅ 已实现 |
| 9 | `maps_distance` | `/v3/distance` | ❌ 未用（见 §4） |
| 10 | `maps_text_search` | `/v3/place/text` | ✅ 已实现 |
| 11 | `maps_around_search` | `/v3/place/around` | ✅ 已实现 |
| 12 | `maps_search_detail` | `/v3/place/detail` | ✅ 已实现 |

### 每个工具的入参（源码逐条核对）

```javascript
maps_around_search      { keywords?, location*, radius? }           // location 必填
maps_text_search        { keywords*, city?, types? }                // keywords 必填
maps_search_detail      { id* }
maps_direction_walking  { origin*, destination* }
maps_bicycling          { origin*, destination* }
maps_direction_driving  { origin*, destination* }
maps_direction_transit_integrated { origin*, destination*, city*, cityd* }  // 跨城必须
maps_distance           { origins*, destination*, type? }           // type: 0直线/1驾车/3步行
maps_geo                { address*, city? }
maps_regeocode          { location* }
maps_ip_location        { ip* }
maps_weather            { city* }
```

---

## 1. 关键发现：搜索返回的字段被**裁剪**了

MCP Server 在返回给模型前会**重新构造 POI 对象**，只保留 5 个字段：

```javascript
// 源码 handleAroundSearch / handleTextSearch
pois: data.pois.map((poi) => ({
    id: poi.id,
    name: poi.name,
    address: poi.address,
    typecode: poi.typecode,
    photos: poi.photos?.length > 0 ? poi.photos[0] : undefined
}))
```

**实测确认**：直接调用高德 `/v3/place/around` 会返回 **25 个字段**，但经 MCP 后只剩 5 个。

### 字段对照（实测）

| 字段 | 高德原始响应 | 经 MCP | 后果 |
|---|---|---|---|
| `id` | ✅ | ✅ | — |
| `name` | ✅ | ✅ | — |
| `address` | ✅ | ✅ | — |
| `typecode` | ✅ | ✅ | — |
| `photos` | ✅ | ✅ | — |
| **`location`（坐标）** | ✅ | ❌ **被裁剪** | **必须调 `maps_search_detail`** |
| **`type`（中文类别路径）** | ✅ | ❌ **被裁剪** | 类型判断只能靠 typecode |
| `distance` | ✅ | ❌ | 距离必须走路径规划 |
| `business_area` / `biz_ext` / `tel` / `adname` / `cityname` | ✅ | ❌ | 需查详情 |
| `entr_location`（入口坐标） | ✅ | ❌ | 需查详情 |

> **这就是三段式调用链的根源** —— 不是设计偏好，是 MCP 的硬约束。
> 官方示例里 `maps_around_search` 的返回体确实只有 `id/name/address/typecode/photos`。

**实测证据**（`/v3/place/around` 原始响应，25 个字段）：
```
address, adname, atag, biz_ext, biz_type, building, childtype, cityname, distance,
favorite_num, featured_reviews, ..., id, importance, keytag, location, name, parent,
photos, pname, poiweight, shopid, shopinfo, space_num, tel, type, typecode
```

---

## 2. 路径规划四种方式的真实返回结构（全部实测）

| 工具 | 数据根 | 耗时字段 | 距离字段 | 实测值 |
|---|---|---|---|---|
| `maps_direction_walking` | `route.paths[]` | `duration` | `distance` | 1984 米 / 1587 秒 |
| `maps_direction_driving` | `route.paths[]` | `duration` | `distance` | — |
| `maps_bicycling`（v4） | **`data.paths[]`** | `duration` | `distance` | 2457 米 / 590 秒 |
| `maps_direction_transit_integrated` | **`route.transits[]`** | `duration` | `distance` | 3724 米 / 1916 秒 |

### 三种异构结构（本项目归一化层存在的唯一理由）

```
步行 / 驾车  →  route.paths[0].distance / .duration
骑行 (v4)    →  data.paths[0].distance  / .duration      ← data 不是 route
公交         →  route.transits[0].duration / .distance   ← transits 不是 paths
```

**实测确认**：`route.paths[0]` 的字段集是 `['distance', 'duration', 'steps']`；
`route.transits[0]` 是 `['cost', 'distance', 'duration', 'missed', 'nightflag',
'segments', 'walking_distance']`。

> **如果不归一化**，SKILL.md 里就要写三套读取逻辑，模型每次都要在三个结构里认路 ——
> 这正是「看起来正常但实际错」的温床。

---

## 3. `type` 字段：被 MCP 裁掉，但原始 API 有，且信息量很大

**原始 API 返回**：
```
typecode = 050501
type     = 餐饮服务;咖啡厅;星巴克咖啡
```

`type` 是**大类别;中类别;小类别**的中文层级路径。关键价值：

> **第三段（小类）常常就是品牌名** —— `星巴克咖啡`、`瑞幸咖啡`、`星巴克臻选`。
> 所以判断「用户问的是不是这一家」可以直接用 `type` + POI 名称两处证据，
> 不需要品牌→品类的枚举映射表。

### 高德 POI 分类规模（官方编码表，2023-10-13 更新）

```
23 个大类 / 267 个中类 / 869 个小类
typecode 6 位：前 2 位大类 + 中 2 位中类 + 后 2 位小类
010000 = 汽车服务（大类）
010100 = 加油站（中类）
010101 = 中国石化（小类）
```

> **本项目的 `references/typecodes.md` 用 4 位前缀，对应中类层级**，
> 只覆盖 267 个中类里的一小部分。
> 所以它��用途是**消歧**（`0505` 咖啡 / `0506` 茶楼 / `0507` 奶茶），
> **不是穷举映射表**。

### 另一个实测发现：`types` 参数支持中文，但 MCP 只暴露了一半

高德 `types` 参数官方支持「分类代码 **或 汉字**」：

```
/v3/place/around?types=餐饮服务;咖啡厅   → 实测可用
/v3/place/text?types=咖啡厅               → 实测可用
```

但 **MCP 的 `maps_around_search` 没有 `types` 参数，只有 `maps_text_search` 有**。

> **所以类型校验必须以返回结果的 `type`/`typecode` 为准**，
> 不能指望用 `types` 参数在检索阶段就过滤掉。

**实测对照**（`types=餐饮服务;咖啡厅` 实际返回了「来福记鲜烫生料粉」，
typecode=050100/中餐厅）—— 高德的 `types` 过滤并**不严格**，
仍需自己校验。

---

## 4. 未使用的工具：为什么 `maps_distance` 帮不上忙

`maps_distance` 支持直线/驾车/步行距离测量（`type=0/1/3`）。

**但它不能替代路径规划**：

| | `maps_distance` type=3（步行） | `maps_direction_walking` |
|---|---|---|
| 返回 | 只有 `distance` 和 `duration` | `distance` + `duration` + `steps`（分段指引） |
| 实测 | `distance=1378, duration=0` | `distance=1984, duration=1587` |
| 绕路 | ❌ 不含 | ✅ 含 |

> **实测 `duration=0`** —— 直线测量不返回耗时。
> 而本项目的核心产品价值是「**真的到得了**」，需要真实路径耗时与分段指引。
> 所以 `maps_distance` 确实用不上，这��一个**有依据的取舍**，
> 而不是漏做。

---

## 5. 实测发现的两个产品缺陷（本项目已修复）

### 缺陷 A：验证型意图缺失 —— 用户问「附近有星巴克吗」

**修复前实测**：

| 用户输入 | 修复前行为 | 问题 |
|---|---|---|
| 「附近有星巴克吗？」 | `needs_clarification` → 「想找哪一类地方？」 | **问的是是非题，回的是范畴题** |
| 「附近有宜家家居吗？」 | 同上 | 同上 |
| 「附近有火锅店吗？」 | 当成类别检索 | 勉强对，但语义错了 |

**更危险的情形**：若简单地把品牌名映射到品类，用户问星巴克、
系统搜到瑞幸就回答「有，620 米」——**地点真实、数据一致，评测完全抓不到**，
只有用户会发现答非所问。这是**静默失败**。

**修复**：见 §6。

### 缺陷 B：`type` 字段未被使用

修复前 `Poi.from_raw` 只解析 `typecode`，**丢弃了 `type` 字段**。

**影响**：
1. 表外的类别（267 中类之外）无法判断 —— 只能靠 typecode 前缀，够不着
2. 品牌级小类信息白白丢掉
3. 验证型意图无法用 `type` 作证据

**修复**：解析 `type`，新增 `type_parts` / `brand` / `matches_type_name` / `matches_brand`。

---

## 6. 修复方案：意图三分法（不枚举映射）

**核心判断**：用户说的词分三类，处理方式完全不同：

| 词的类型 | 例子 | 意图 | 检索关键词 | 命中判定 | 回答形态 |
|---|---|---|---|---|---|
| **品类词** | 咖啡馆、药店、火锅 | 探索型 | 品类词 | typecode 前缀 | 列出 3 家同类 |
| **品牌名** | 星巴克、宜家 | **验证型** | **品牌名原词** | `type` 小类 **+** POI 名称 | 只答这家在不在 |
| **专有名词** | 星巴克(西湖店) | **验证型** | **原词** | 同上 | 精确到这一家 |

**关键设计：不做品牌→品类的枚举映射。** 理由：
1. 枚举永远追不上 —— 高德有 869 个小类，品牌数无限
2. 枚举化会把「判断」变成「查表」，模型不再理解语义
3. 原始 API 的 `type` 字段**本身就带品牌名**，是数据自带的证据

**实测验证结果**（真实高德 API）：

```
[验证型-品牌命中] 附近有星巴克吗？
  → status=ok
  → 「星巴克」存在，3 家：星巴克(杭州大厦C座店) 84 米 / 星巴克臻选(D座) 337 米
                           / 星巴克(武林广场地铁站店) 442 米
  → 工具调用 21 次，全部 ok

[验证型-品牌未命中] 附近有星巴克咖啡专门店吗？
  → status=no_result
  → 「没有找到「星巴克咖啡专门店」」+ 建议换个更准的名字或扩大范围
  → 检索关键词用的是原词，未退化成品类词

[验证型-品类不该触发] 附近有咖啡馆吗？
  → status=ok，探索型，列出 3 家咖啡馆（含 Peet's、101CAMP 等非品牌连锁）
```

**Mock 后端同步对齐**：Mock 的品牌检索行为与真实 API 一致 ——
`keywords=星巴克` 返回 1 条（真实 API 返回 5 条星巴克），
`keywords=星巴克咖啡专门店` 返回 0 条（真实 API `count=0`）。

---

## 7. 其他实测数据（可用于后续优化）

### 各接口实际延迟（杭州，单次调用）

| 接口 | 耗时 |
|---|---|
| `maps_around_search` | ~4.7–5.1 秒 |
| `maps_search_detail` | ~4.6–4.8 秒 |
| `maps_direction_walking` | ~4.7–4.8 秒 |
| `maps_text_search` | ~4.8 秒 |

> **约 4.7 秒/次是网络往返**（本机到高德），不是本地开销。
> **一个探索型请求要 21 次调用 → 串行约 99 秒。**
>
> **这是本项目最明显的优化空间**：`maps_search_detail` 与
> `maps_direction_walking` 对每个候选都是独立调用，**完全可以并发**。
> 并发后 21 次 → 3 波，约 15 秒。
>
> 同时也说明：**工具调用成功率与延迟必须分开度量** ——
> 成功率是 100%，但延迟高得影响体验。

### 其他实测结果

| 项 | 结果 |
|---|---|
| `maps_around_search(keywords=咖啡, radius=1000)` | `count=154`，返回 20 条 |
| `maps_around_search(keywords=星巴克, radius=2000)` | `count=49`，返回 20 条 |
| `maps_around_search(keywords=星巴克咖啡专门店, radius=500)` | `count=0` → **不存在的品牌返回空，不会瞎给同类** |
| `maps_geo(address=杭州武林广场)` | `location=120.163325,30.271001, level=兴趣点` |
| `maps_regeocode` | 返回 `formatted_address` + `addressComponent`（含 `district`/`township`/`businessAreas`） |

---

## 8. 对项目的三条实质影响

### ① 三段式调用链是 MCP 的硬约束，不是设计偏好

MCP 裁掉了 `location` —— 这是**实测确认的事实**，
写进文档时可以说「读了官方源码 + 实测确认字段裁剪」，
而不是「我以为」。

### ② 归一化层的存在理由被实测夯实

三种异构结构全部实测确认。
`maps_distance` 不能替代（`duration=0`、无绕路、无分段指引）——
**这是有依据的取舍，不是漏做**。

### ③ `type` 字段应该被用起来

它同时解决三件事：表外类别判断、品牌验证、解释性推荐理由。
**修复前它被丢弃了 —— 修复后成为验证型意图的核心证据。**

---

## 附：复现方式

```bash
# 1. 下载官方 MCP Server 源码
npm pack @amap/amap-maps-mcp-server
tar -xzf amap-amap-maps-mcp-server-0.0.8.tgz
#   → package/build/index.js

# 2. 真实 API 探查（需 .env 中的 AMAP_MAPS_API_KEY）
python -m gaode_skill.cli eval --executor reference
```

**安全约束**：`.env` 已被 `.gitignore` 忽略；`tests/conftest.py` 在测试开始前
清空所有 `AMAP_*` / `LLM_*` / `JUDGE_*` 环境变量，
保证测试**永不接触真实凭证、也永不发起真实网络请求**。
