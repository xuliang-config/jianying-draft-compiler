# 罕见步骤参考（蒙版 / 抠图 / 混合模式 / 字幕 / 贴纸）

> 这份文件从 `SKILL.md` §1.11–1.16 搬出来，**字段与枚举一字未改**，只为了不占每步都重发的正文。
> （**唯一例外**：§1.16 的「可用性结论」已按实测更新 —— 贴纸/花字并非"无来源"，见该节。）
> **spec 模式下这些能力都有对应字段**（`visual.mask` / `visual.chroma` / `visual.mix_mode` / `visual.beauty` /
> `subtitles` / `stickers[]`），写法以 `references/spec-template.md` §三为准。本文件写的是**库级字段与坑**
> （单位、枚举、一个片段只能挂一个、重复添加会抛 `ValueError` 等），写脚本或核对落盘 JSON 时读。
> **参数与枚举细节以本文件为准，不要凭记忆猜**。
> （贴纸/花字需要 `resource_id`：**可从本机剪映缓存离线枚举**，但只在资源包已落盘时可用 —— 见 §1.16 与 `SKILL.md` §4.1。）

### 1.11 mask — 蒙版

```yaml
- type: mask
  bind: "overlay_clip"
  mask_type: "圆形"
  center_x: 0.0; center_y: 0.0
  size: 0.5; feather: 5
```

**MaskType**（6 个）：`线性`, `镜面`, `圆形`, `矩形`, `爱心`, `星形`

#### API 翻译

```python
seg.add_mask(MaskType.圆形, center_x=0.0, center_y=0.0,
             size=0.5, rotation=0.0, feather=5, invert=False)
# 矩形蒙版额外支持：rect_width=..., round_corner=...
```

| 参数 | 单位 | 说明 |
|---|---|---|
| `center_x` / `center_y` | **素材像素** | 以素材像素为单位，默认素材中心（**不是归一化 -1~1**） |
| `size` | 素材高度比例 | 主要尺寸，默认 0.5 |
| `rotation` | 角度 | 顺时针旋转角度 |
| `feather` | **0~100** | 羽化 |
| `round_corner` | **0~100** | 仅矩形蒙版 |

> 一个片段只能有一个蒙版，重复添加会抛 `ValueError`。

---

### 1.12 chroma — 色度抠图

```yaml
- type: chroma
  bind: "greenscreen_clip"
  color: "#00FF00FF"
  intensity: 30
  edge_smooth: 5
```

#### API 翻译

```python
seg.add_chroma(color, intensity=20.0, shadow=0.0, edge_smooth=0.0, spill=0.0)
```

| 参数 | 单位 | 默认 | 说明 |
|---|---|---|---|
| `color` | `#RRGGBBAA` | 必填 | 抠图关键色，不透明度应取最大 `FF` |
| `intensity` | 0~100 | `20.0` | 强度 |
| `shadow` | 0~100 | `0.0` | 阴影 |
| `edge_smooth` | 0~100 | `0.0` | 边缘羽化（剪映会员功能） |
| `spill` | 0~100 | `0.0` | 边缘清晰（剪映会员功能） |

> 一个片段只能有一个色度抠图，重复添加或颜色格式无效会抛 `ValueError`。

---

### 1.13 mix_mode — 混合模式

**MixModeType**（10 个）：`正片叠底`, `颜色减淡`, `颜色加深`, `线性加深`, `柔光`, `强光`, `滤色`, `叠加`, `变亮`, `变暗`

```python
seg.set_mix_mode(MixModeType.滤色)
```

---

### 1.14 beauty — 美颜（库没有该步骤，改拼 `figure` 素材）

库未提供美颜 API ⇒ 视图中**没有 `beauty` 步骤类型**。要美颜就自己拼一条 `type` 为 `figure` 的素材、
挂进片段 `extra_material_refs`：id 与键名照抄 `references/beauty-panel.md`（⭐ 图片 / 视频片段都已目视验收）。见 `SKILL.md` §6.2。

---

### 1.15 srt — 导入字幕

```yaml
- type: srt
  source: "D:/vido/subtitle.srt"
  track: "字幕"
```

```python
draft.import_srt(srt_path, track_name,
                 time_offset=0.0,              # 整体时间偏移，单位微秒
                 style_reference=None,         # 传入一个 TextSegment 作为样式参考
                 text_style=TextStyle(...),    # 直接给样式（与 style_reference 二选一）
                 clip_settings=ClipSettings(transform_y=0.0))   # 见下方默认值警告
```

> ⚠️ **字幕类型由 `TextStyle.auto_wrapping` 决定**（库 `text_segment.py:446`）：`True ⇒ subtitle`，`False ⇒ text`。`import_srt` 默认是 `True`；手写 `TextSegment` 时必须显式 `TextStyle(auto_wrapping=True)`，否则落成普通文字、`type=text`，字幕同步检查会跳过它。⚠️ **仅字幕用 `True`；标题/花字/文字包装保持 `False`（`type=text`）**，否则标题会被误做成字幕。
>
> ⚠️ **`clip_settings` 的真实默认值不是 `None`，而是 `ClipSettings(transform_y=-0.8)`。**
> 也就是说**省略这个参数**，字幕会被强制放到 `transform_y=-0.8`（画面靠下位置）。
>
> 只有**显式传 `None`**，才会沿用 `style_reference` 的画面设置。
> **「省略」和「传 None」不等价** —— 这是最容易踩的一处。
>
> | 写法 | 结果 |
> |---|---|
> | 省略不写 | 字幕落在 `transform_y=-0.8` |
> | `clip_settings=None` | 沿用 `style_reference` 的画面设置 |
> | `clip_settings=ClipSettings(transform_y=0.0)` | 字幕居中（推荐，与其它文字步骤一致） |

> ⚠️ **轨道不需要预先创建** —— 库文档写明：轨道不存在时**自动创建**
> 并插入到当前视频/文本轨的前景侧。这与本 skill 其它步骤的「轨道须先创建」规则**不同**。
>
> ⚠️ `style_reference` 是一个 `TextSegment`。库文档特别提示：
> **默认不会沿用参考片段的 `clip_settings`**，若需要请显式传 `clip_settings=None`。
>
> ⚠️ `time_offset` / `style_reference` / `text_style` / `clip_settings`
> 全部是**仅限关键字**参数（`time_offset` 之前有 `*`）。

---

### 1.16 sticker — 贴纸

> ⚠️ **可用但有条件**（本节可用性结论已按实测更新）：
> `resource_id` 在本机剪映缓存里确实有，但**只有资源包已落盘的 ID 才可能渲染**。
> 判定规则与失败形态见 `SKILL.md` §4.1 / §6.5。
>
> **ID 只能来自 `references/` 下的参考表**（`effects-index.md` / `stickers-panel.md` / `bubble-panel.md` /
> `huazi-panel.md` / `beauty-panel.md`）**或用户明确给出**；⛔ **不要自己扫缓存找 ID**。
> 表里没有想要的效果 ⇒ **请用户在剪映里用一次，然后告诉我们**，由我们从缓存里挖出来补进参考表。
> **绝不凭名字猜测、绝不编造。**

**写法**（ID 来自上述合法来源时）：

```yaml
- type: sticker
  bind_as: "heart_sticker"
  resource_id: "<参考表里查到的 19 位 ID，或用户给出的 ID>"   # ⚠️ 绝不凭名字猜、绝不编造
  track: "贴纸"
  timerange: {start: "1s", duration: "3s"}
```

```python
seg = StickerSegment(resource_id, Timerange(...), clip_settings=ClipSettings(...))
draft.add_segment(seg, "贴纸")
```

> ⚠️ 库**不校验** `resource_id`。填错不会报错，脚本照常成功，但在剪映里会「资源加载失败」。
> 因此**绝不能猜** —— 拿不到就问用户（详见 §4.1）。

---
