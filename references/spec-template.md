# spec-template：规划与规格（唯一规范入口）

> **本文件只写结构与纪律，不写内容配方。**
> 八项是提示不是必答；允许"不做"，不设覆盖率/评分。
>
> **2026-11-20 起流水线**：素材情况 → `aj-proposal.md`（规划）→ `aj-spec.json`（实现细节）
> → `aj_run.py --build` 编译器出草稿 → 结构六项校验。**⛔ 中间不写 Python。**

---

## 一、输入（调用方每轮给）

- **用户原话**（逐字）
- **素材摘要**（文件名、时长、宽高/朝向、亮度/清晰度/运动量、≥5s 视频的高光窗口、语音 cues、拍点）
- **事实时效**：新增/改名素材先 `aj_rescan.py --in <素材夹>` 补事实再写 spec；spec 只认事实里的素材名，`看帧图` 能看 ≠ 事实能用
- **节拍与 BGM**（首个拍点/间隔/高潮窗口/静音段；本机曲库列表）
- **样片画像**（有样片时：切点/转场/色调/文字带/开场帧）
- **能力边界**：可用（裁切/缩放/位置、亮度/对比度/饱和、滤镜/特效/动画（入场/出场/组合）、转场、**静态蒙版**、文字、文字动效、原声/BGM、音量/淡入淡出、变速、镜像翻转、画中画/分屏、节拍；**色度抠图、混合模式、画布背景填充、画面裁切、美颜/美型（`figure`）、贴纸、花字、气泡、导入 SRT 字幕、BGM 淡入淡出＋场景音/音色/声音成曲**）｜不可用（锐化、色温、TTS 配音、自动写文案、**蒙版移动/蒙版动画/蒙版转场**、自定义字体文件、导出视频）

---

## 二、输出 A：`aj-proposal.md`（规划，人读）

固定四节，结构固定、内容自由。**顺序 = 两道闸**：闸一 创作稿（承诺块）→ 闸二 施工图（承载位表）→ 才允许写 `aj-spec.json`。

```markdown
# 剪辑方案

## 一、创意主张
（一句话：让观众记住什么；依据哪段素材/哪句话）

## 二、剪辑规划

**承诺块（每条三行，不许省结构）**

C1 开场裂开
- 意图：观众第一眼就知道「这一天可以被倒着看」，不靠字幕解释。
- 可观察后果：0.00–2.00s 画面被一条竖直分界分成两半，左右两半互为反像（同一段素材）；分界从中心向两侧各移开 20% 画幅；取 X 素材 0–2s。
- 验收：播放前 2 秒能看见画面"裂开"并向两侧让开；全程无文字。

C2 …

（5 条不是配额：允许合并、允许写"不做"，但留下的承诺三行不许省。）

⛔ 承诺正文不许出现手法名（滤镜/转场/动画/蒙版/特效的枚举名）或 spec 字段名（`keyframes` / `transition` 这类）。
   只能靠枚举名说清的承诺 = 还没想清楚"观众看到什么"。
⛔ 通用句不算：「画面有冲击力」「节奏明快」「有质感」—— 换个片子照样能用 ⇒ 不是可观察后果。
✅ 「0.00–2.00s 画面竖直裂成两半、左右两半互为反像，向两侧各让开 20% 画幅」。
❌ 「开场三镜依次 镜像翻转 / 横向滑动 / 滑动」—— 三个都是枚举名，零时间、零画面、零数量。

**每条承诺要覆盖的决策级内容（提示，不是必答清单；只写决策级：⛔ 特效 ID / 字号 / 音量 / 逐帧参数）**

- 主张与赌注：一句话主张（≤30 字）；本片赌什么（观众记住的瞬间/判断）；最大风险 + 预案；置信度 high / medium / low。
- 结构（段级）：段与成片时间 / 观众问题 / 留存角色；至少一次转折（哪两段之间、哪两个维度变化：镜头长度/声音/色彩/运动/文字）；至少一个纯净镜头（无文字/滤镜/特效/动画/变速/调色/淡入淡出，只硬切进出）＋时间段；节奏落差（≥1 长 hold、≥1 短切）；拍点是参考不是网格，至少一段跨多个拍点不切；成片段时间总和 = 全片总时长。
- 语法：母题/连接靠画面事实（形状/运动/构图/色彩），不靠旁白解释；色彩基线＋例外（⛔ 逐段滤镜拼盘）；转场 ≤2 族及触发规则（硬切算 1 族；⛔ 每刀换花样；闪白/爆闪/抖动类只在用户点名或卡点片用）；文字/字幕有或无、几条、时机（用户没要求不生成）；声音（BGM 模式、关键拍点、静音；⛔ 编造 SFX/配音）；特效/动画/变速只服务 1–2 个强调点。
- 取舍：用哪些/不用哪些/为什么；重复使用要有母题理由；≥3 条本片风险型"不做什么"；≥1 处"哪里不剪"。
- 交付契约：锁定项 ≤5（母题/高潮/转折/纯净镜头/结尾）；自主项（AJ 可调实现，不改锁定项）；偏差 `计划 X → 实际 Y → 原因（素材事实 / 技术限制）→ 建议替代`。
- 品类校准：20s 概念 vlog = 1 个转折 + 1 个纯净镜头 + ≤2 族转场；快切/卡点片允许短切，但至少一段跨拍点不切；口播/字幕按用户要求，未要求不生成；10s 内单概念片走 3 行最小版（主张一句 / 结构两行 / 不做 ≥2 条）。

**承载位表（闸二；先于 spec 存在，零静默丢失）**

| 承诺 | 承载位（spec 字段） | shot | 时间窗 | 兑现/近似 |
|---|---|---|---|---|

- 承载位列只写 spec 字段名：`visual.filter/filter_intensity/effect/anim/mask/fade/speed/adjust/keyframes/transition/flip/crop/chroma/mix_mode/background/beauty`、`layers[]`（含 `layers[].scale/position/flip/keyframes/crop/chroma/mix_mode/background/beauty`）、`text[]`（含 `text[].style/anim/font/effect/bubble/border/background/shadow`）、`stickers[]`、`subtitles`、`audio`、`globals.bgm`（含 `fade_in_s/fade_out_s/effects`）；写"镜面滑动"这类手法名的，不算承载位。
- 每行绑 shot id + 时间窗；全片级（色彩基线、BGM）写 `all` + 时间段。
- 写不出承载位 ⇒ 承诺不可执行 ⇒ 回写承诺块（标「补记」），⛔ 在 spec 里发明。
- spec 里每个非 null 执行字段都应能指回一行；找不到的算孤儿，最多 1 条并写原因。
- 近似必须写差在哪（"库无蒙版关键帧 ⇒ 两层镜像 + 位移近似，边缘会露出底轨"），不许写"效果相近"。

**执行落地**：承诺与承载位都必须落进 spec 的执行字段 `visual.*` / `text[]` / `audio` / `layers[]`；
只写在 proposal 里的处理**不会执行**（编译器只读 spec）。
custom 模式写完 proposal+spec **停下等用户回话**：`review_state` 只能填 `pending_review`，自批无效。
旧口径「八项是提示不是必答」仍然成立：承诺允许"不做"，不设覆盖率/评分。

## 三、分镜表
（闸二填完承载位表后写；回答"这镜放什么"）

| # | 素材 | 源入-出(s) | 画面处理 | 文字 | 音频 | 作用 |

## 四、不确定与冲突
- …
```

路径：与 `aj-facts.json` 同级。

**两道闸怎么过**

- **闸一（承诺）**：每条承诺三行齐（意图 / 可观察后果 / 验收）；可观察后果三要素 = `[时间或镜号]` + `[可指认的画面或声音变化]` + `[数量]`，缺一不合格；零手法名、零 spec 字段名；验收是"播放时能看见/听见"的句子。
- **闸二（承载位）**：每条承诺 ≥1 行承载位；每行有 shot id 与时间窗；承载位列只写 spec 字段名；spec 全覆盖，孤儿 ≤1 并写原因。
- 两闸都过才 `--build`。判定不靠执行器（六项检查不变），靠固定标签让缺项一眼可见：文件里 `可观察后果：` 与 `承载位` 两个词各应出现 ≥5 处。
- 顺序：承诺块 → 承载位表 → 分镜表 + `aj-spec.json`。⛔ 反过来写（先写 spec 再补表）会把表写成自评。
- 查真实枚举名只发生在填承载位表时（`enums-quickref.md` / `semantic-tags.md`）；写承诺时不读手法菜单。

---

## 三、输出 B：`aj-spec.json`（实现细节，机器读）

**这是编译器的唯一输入**：镜头怎么排、每镜取哪段、挂什么滤镜/转场/动画/文字/BGM，全部写成字段。

```json
{
  "version": 1,
  "request_host": "用户原话（调用方回填，模型不写）",
  "signature": "调用方回填",
  "globals": {
    "canvas": {"width": 1080, "height": 1920, "fps": 30},
    "duration_s": 20.0,
    "bgm": {"mode": "none", "file": "", "in_s": 0, "out_s": 0, "volume": 0.6},
    "draft_name": "可选：草稿名"
  },
  "shots": [
    {
      "id": 1,
      "material": "clip.mp4",
      "src_in": 2.1,
      "src_out": 5.4,
      "visual": {
        "scale": 1.0,
        "position": [0, 0],
        "filter": "奶油",
        "effect": null,
        "anim": {"intro": "折叠开幕", "outro": "渐隐", "group": null},
        "mask": null,
        "fade": null,
        "speed": 1.0,
        "transition_out": "叠化"
      },
      "text": [
        {"content": "实际要上的字", "start_s": 0.0, "end_s": 3.0, "role": "hook",
         "anim": {"intro": "逐字显影", "outro": null, "loop": null}}
      ],
      "audio": {"source": "original", "volume": 1.0}
    }
  ],
  "unknowns": [],
  "conflicts": [],
  "review_state": ""
}
```

### 字段约束

| 字段 | 约束 |
|---|---|
| `version` | 当前 `1` |
| `request_host` / `signature` | 调用方回填；模型**不写** |
| `globals.canvas` | 宽高/帧率 > 0；画幅按入轨素材与用户要求定 |
| `globals.duration_s` | > 0；用户点名时长时按用户；**各镜 `(src_out - src_in) / visual.speed` 之和必须等于它**（容差 = max(50ms, 2 帧)；拍点细分写在镜内，⛔ 别只写少数镜头再让编译器重复补满） |
| `globals.bgm.mode` | `none` / `local` / `material`；`local` 的 `file` 写 `local_bgm.songs[].name`，**没有 name 时写 `audio` 的文件名**（含或不含扩展名都认；⚠️ 真实音频路径 = `AJ_FACTS['local_bgm']['songs'][i]['audio']`，⛔ 别拼素材夹路径）；`material` = 用素材里的音乐：`file` 写**源素材名** —— 音频素材，或**带音轨的视频**（编译器先用剪映自带 ffmpeg 抽轨到 `AJ_TMP` 再当音频素材，spec 仍写源视频名，⛔ 别写抽出来的临时 wav）；`none` 时 `file` 留空、`in_s/out_s` 可省 |
| `globals.bgm.in_s/out_s/volume` | 非 `none` 时 `0 ≤ in_s < out_s`，且 `out_s` **不能超过该音乐素材本身的时长**（源文件绝对秒；`music.wav` 20s ⇒ `out_s ≤ 20`，超了库直接报错）；`out_s-in_s` 按 `duration_s` 取（短了尾段就没有音乐）；音量 0~1.5 |
| `shots[].material` | 必须在事实素材里，且唯一可解析 |
| `src_in / src_out` | `0 ≤ in < out ≤ 素材时长`（秒） |
| `visual.filter/effect/transition_out` | 真实枚举名或 `null`，**且类要对**（同名词跨类常见，拿不准读 `semantic-tags.md` §4.5）；转场可选面很宽（`叠化/模糊/推近/拉远/溶解推进/渐变擦除/滑动/开幕/分割/漩涡/翻页/胶片…`，抽样 93 个见 `enums-quickref.md`），按本段内容挑，⛔ 别每刀都叠化；闪白/故障/震动类只在卡点/快闪片或用户点名时用 |
| `visual.anim.intro/outro/group` | 视频动画三槽：`IntroType` / `OutroType` / `GroupAnimationType` 的真实名或 `null`；**组合动画与入场/出场互斥**（同片段只能二选一，库会报 ValueError） |
| `visual.animation` | 旧单值写法（按**入场**算）；建议改用 `visual.anim`。两个都写时以 `anim` 为准 |
| `visual.mask` | **静态蒙版**：`type` ∈ `线性/镜面/圆形/矩形/爱心/星形`；`center_x/center_y` 单位是**素材像素**（不是归一化）；`size`=素材高度比例、`feather` 0~100、`rotation` 角度；矩形另有 `rect_width` / `round_corner`（0~100）。一个片段只能一个蒙版；⛔ 蒙版**不能打关键帧**（库无蒙版属性）⇒ 不做蒙版移动/蒙版动画/蒙版转场 |
| `visual.fade.in_s/out_s` | 淡入/淡出秒数，≥ 0；不用就整块省掉 |
| `visual.speed` | 速度倍率 > 0（1.0=原速；0.5=慢放、2.0=快放）；镜内时长按 `(src_out - src_in) / speed` 折算 |
| `visual.adjust` | 亮度/对比度/饱和度，各 `-1.0~1.0`（0=原值）；只写要调的项，整段恒定；不用就整块省掉 |
| `visual.keyframes` | 镜内关键帧：`[{"prop":…, "t":…, "value":…}]`；`t` 是**镜内相对秒**，同一 prop ≥2 点、`t` 递增、末点 ≤ 该镜折算后时长（编译器钳到镜尾前 1ms）；`prop` ∈ `scale_x/scale_y/position_x/position_y/rotation/alpha/volume/brightness/contrast/saturation`，**⛔ 不写 `uniform_scale`**（缩放写 `scale_x`+`scale_y` 成对）。值域：scale 0.01~10、alpha 0~1、rotation -360~360、position -2~2、volume 0~1.5、亮度/对比度/饱和 -1~1。同属性的另一来源必须留空：`visual.scale` / `visual.position` / `audio.volume` / `visual.adjust` 与同名关键帧**二选一** |
| `visual.transition` | `{"type": 转场真名, "duration_s": 秒}`；与旧 `transition_out` **二选一**；`0.1 ≤ duration_s ≤ min(本镜,下一镜)/2`；只对非最后一镜生效 |
| `visual.flip` | 画面镜像：`{"h": true/false, "v": true/false}`（h=左右翻转、v=上下翻转）；缺省不写。只翻画面，不动位置/缩放 |
| `visual.filter_intensity` | 滤镜强度 0~100（缺省 100）；只在写了 `visual.filter` 时有意义；相邻镜「同滤镜且同强度」才合并成一条区间 |
| `visual.crop` | 画面裁切：8 个归一化角点 `upper_left_x/y`、`upper_right_x/y`、`lower_left_x/y`、`lower_right_x/y`，各 0~1（左上原点）；**8 键必须写全**，未知键报错；缺省 = 不裁 |
| `visual.chroma` | 色度抠图：`{"color": "#RRGGBB" 或 "#RRGGBBAA", "intensity"/"shadow"/"edge_smooth"/"spill": 0~100}`；一镜一段只有一个抠图；`edge_smooth`/`spill` 是剪映会员功能，落盘照写但未开会员时不保证生效（要如实说明） |
| `visual.mix_mode` | 混合模式真名（10 个：`正片叠底/颜色减淡/颜色加深/线性加深/柔光/强光/滤色/叠加/变亮/变暗`），查 `enums-quickref.md` |
| `visual.background` | 画布背景填充：`{"type": "blur" 或 "color", "blur": 0~1, "color": "#RRGGBB(AA)"}`；素材比画布小时补边用（模糊铺底 / 纯色底） |
| `visual.beauty[]` | 美颜/美型/美妆/美体：`[{"effect_id": 19 位, "effect_type": 20~24, "intensity": 0~100, "intensity_key"?, "adjust_name"?, "category_id"?}]`；id 只从 `references/beauty-panel.md` 取；`intensity_key`/`adjust_name` 按该条自己的键写（瘦脸：`face_adjust_TotalFace`/`intensity`；大眼：`face_adjust`/`face_adjust`），缺省均 `intensity` |
| `text[].font` | 库内置字体名（`FontType` 真名，798 款，如 `A1明朝`）；⛔ 不写字体文件路径 |
| `text[].effect` | 花字：19 位 id，只从 `references/huazi-panel.md` 取；**id 无效 ⇒ 该段文字连本体一起消失**（宁可不用也别猜） |
| `text[].bubble` | 气泡：`{"effect_id", "resource_id"}`，两个填同一个 19 位 id（`references/bubble-panel.md`）；优先用已落盘的 6 个包 |
| `text[].border` | 文字描边：`{"alpha": 0~1, "color": [r,g,b] 各 0~1, "width": 0~100}` |
| `text[].background` | 文字底框：`{"color": "#RRGGBB", "style": 1/2, "alpha"/"round_radius"/"height"/"width"/"horizontal_offset"/"vertical_offset": 0~1}` |
| `text[].shadow` | 文字阴影：`{"color": [r,g,b] 各 0~1, "alpha": 0~1, "diffuse"/"distance": 0~100, "angle": -180~180}` |
| `stickers[]` | 顶层数组（**成片绝对秒**）：`{"resource_id": 19 位, "track"?, "start_s", "end_s"（0 ≤ start < end ≤ duration_s）, "scale" > 0, "position": [x,y], "alpha": 0~1, "rotation": -360~360, "flip"?: {h,v}, "keyframes"?: [{"prop","t","value"}]}`；`t` 相对**贴纸片段起点**、≥2 点递增；id 只从 `references/stickers-panel.md` 取（资源包未落盘 ⇒ 剪映联网下载或整段空白） |
| `subtitles` | 顶层对象：`{"srt", "track"?, "offset_s"?, "position_y"?, "style"?}`；`srt` 写素材名（先跑 `--speech`，用其 `speech.srt_path`）或**绝对 `.srt` 路径**；`offset_s` 整体平移；`position_y` −2~2（缺省 −0.8）；`style` 键同 `text[].style`；字幕在独立轨、按 `subtitle` 类型落，不占 `text[]` |
| `globals.bgm.fade_in_s/fade_out_s/effects` | BGM 淡入/淡出秒数（≥0，两者之和 ≤ 音乐区间）；`effects: [{"type", "params"}]` —— `type` 是场景音/音色/声音成曲真名（三类各只加一条），`params` 是 0~100 数字或 null，**条数不能超过该音效的参数个数**（多了库报 ValueError） |
| `text[].style` | 可选，覆盖 role 的字号/颜色等：`size` 3~30、`color` `[r,g,b]` 各 0~1、`bold/italic/underline/vertical` true/false、`align` 0/1/2、`alpha` 0~1、`letter_spacing/line_spacing` 整数；未知键报 `schema`。位置仍由 `role` 决定 |
| `text[].anim.intro/outro/loop` | 文字动效：`TextIntro` / `TextOutro` / `TextLoopAnim` 的真实名或 `null` |
| `text[].content` | 非空 |
| `text[].start_s/end_s` | **镜头内相对秒**：`0 ≤ start < end ≤ 该镜折算后时长` |
| `text[].role` | `hook`/`body`/`subtitle`/`cta`/其它；自由字符串。**缺省字号与位置由它决定**（hook=12 粗体靠上、cta=9 粗体、subtitle=5 靠下、其它=7 下方；居中、自动换行）；要改字号/颜色等用 `text[].style` 覆盖 |
| `review_state` | `pending_review` / `approved` / `rejected`；**custom 模式**（`aj-config.json` 的 `work_mode`）只有 `approved` 才允许编译，且 `approved` 必须晚于用户最后一次回话（执行器按调用方写的 `aj-intent.json.at` 判，模型自批无效）；default 忽略此键 |
| 其它解释字段 | `why` / `evidence` / `meta` / `tone.why` 等**已停用**：不要求写，写了编译器也不读；解释写在 proposal |

**编译器口径**（判断"写了会不会生效"先看这里，⛔ 别去读 `aj_run.py`）：
- `transition_out` 只对**非最后一镜**生效（片尾没有下一镜可接，写了也不落）；转场时长用库默认，spec 不控制。要控时长写 `visual.transition{type,duration_s}`（与 `transition_out` 二选一）。
- `filter` / `effect` 是**整镜区间**；相邻镜同值会自动合并成一条区间；滤镜强度由 `visual.filter_intensity` 控（缺省 100）。
- `crop` / `chroma` / `mix_mode` / `background` / `beauty` 是**整镜（整层）恒定**，不支持关键帧；都在片段入轨前挂好。
- `fade` 作用在该镜首尾；`adjust` 用首尾两个关键帧把值**固定为常量**（不是渐变）。
- `keyframes` 是**逐点关键帧**（线性插值），`t` 按镜内相对秒落；末点与 `adjust` 同口径钳到镜尾前 1ms；同一属性的静态值（`scale`/`position`/`audio.volume`/`adjust`）必须留空。⛔ 与入场动画里的「渐显」重复做一次淡入（两者都做就是淡两次，择一）。
- `bgm` 从成片 0 秒起铺，长度 = `out_s-in_s`。
- 画幅与入轨素材不一致（竖素材进横画布等）**只提示、不判失败**；硬门槛只有结构六项。
- 文字样式：缺省按 `role`，`text[].style` 覆盖字号/颜色/对齐/透明度等；位置仍由 `role` 决定。

字段语义以本文件为准；只有某条报错的 detail 指到具体实现、且本文件没覆盖时，才允许读 `aj_run.py` 对应那一段。

**动效承载位**（`anim` / `mask` / `fade` / `speed` / `text[].anim`）是**规划承载位，不是必填清单**：
方案里定了什么就写什么，没定的整块省掉或写 `null`；⛔ 不为填满而加（示例里 `mask`/`fade` 就是 `null`：
只有需要局部遮挡/聚焦或淡入淡出时才写，格式见上表）。`anim.intro` 按素材与开场意图选（`折叠开幕`/`向上滑动`/`渐显`…），
⛔ 别每片都套同一个值。**只写在 proposal 散文里的动效会被丢掉**（"开场动画"被压成镜内渐显就是这种丢失）；
用户点名了开场/转场/蒙版/动效时，先在 spec 里落位再编译。
名字按调性与内容自选（见 `enums-quickref.md` / `tone-families.md`），⛔ 别照抄示例值。

**叠层与主轨**：主轨 `shots` 只写主画面；画中画/分屏写在**同一镜的 `layers[]`**，⛔ 不要把叠层写成第二个 shot。
`layers[]` 字段：`type` ∈ `pip/split`（文字层走 `text[]`）；`material`；`src_in/src_out`；`start_s/end_s`
（**镜内相对秒**，须落在镜内）；`scale` > 0（PIP 默认 0.2–0.3）；`position` `[x,y]`；`track` 辅轨名。
另有 `flip`（同 `visual.flip`）与 `keyframes`（与 `visual.keyframes` 同构：`t` 相对**该图层片段起点**，
范围 `[0, end_s-start_s]`；写 `scale_*`/`position_*` 关键帧时不再写静态 `scale`/`position`，二选一）。
图层同样支持 `crop` / `chroma` / `mix_mode` / `background` / `beauty`（字段与 `visual.*` 完全一致，只作用于该层片段）。
图层音量恒为 0。
缺素材/越界/同轨重叠由编译器 warn 跳过，不落空壳层。

**贴纸与字幕挂在顶层**：`stickers[]`（成片**绝对秒**）与 `subtitles`（整片导入 SRT）都是成片级字段，
与 `globals.bgm` 同级，⛔ 不占 `shots[]`、⛔ 不为贴纸新增 shot；字幕轨由库自动创建。
有口播/要字幕的片，先跑 `--speech` 让事实里出现 `speech.srt_path`，`subtitles.srt` 直接写素材名。

**禁止**：待定/占位符/空 shot；未在事实里的素材名；所有镜 `cut` 光。

---

## 四、事实读数（`AJ_FACTS`）

素材事实是**结论性数字**，2026-11-20 起已瘦身：没有关键帧、逐帧数组、能量曲线、文字区域 —— ⛔ 不要引用这些键。

| 素材类型 | 可读字段 | 不存在 / 易错 |
|---|---|---|
| 视频 ≥5s | `duration`、`width`、`height`、`fps`、`brightness`、`sharpness`、`motion_per_s`、`visual.highlights[]`、`visual.cuts_s[]`、`speech.cues[]`、`beats.onsets[]`、`beats.silence_segments[]`、`beats.pad_s` | ⛔ `keyframes`、`sharpness_all`、`motion_all` |
| 视频 <5s | 同上，但**没有 `visual` 层** | ⛔ `visual.*`（未发布） |
| 图片 | `width`、`height`、`duration`（恒 0，无真实时长） | ⛔ `brightness` / `sharpness` / `motion_per_s` / `visual` / `speech` / `beats` |
| 音频 | `duration`、`beats.onsets[]`、`beats.silence_segments[]`、`speech.cues[]`（识别出人声时） | ⛔ `visual` / `width` / `height` |

- 数值单位：`duration` 是**微秒**，`src_in/src_out` / `duration_s` 是**秒**；别混。
- 数组可能为空：用 `highlights` / `cuts_s` / `cues` / `onsets` 前先确认非空；空就改用 `duration` / `motion_per_s` 等标量。
- 时长为 0 的图片不能算进 `duration_s` 的时长账，只能给固定停留时长（写在 `src_out - src_in`，图片忽略源上限）。
- 不要用形容词猜画面内容；不编造素材名、节拍、BGM。

---

## 五、底线（创作提示，不是校验项）

1. **默认高清偏暖、清晰优先**（不出灰片/模糊片）。
2. **违禁手法不用**：闪白、爆闪、抖动、震动、放大镜（用户点名除外）。
3. **特效/转场配额**：**不设全片数量上限**（按内容需要来）；强度低档起步，⛔ 不靠堆特效撑场。
4. **用户明确说过的**（素材、时长、禁用项、画幅、**点名的开场/转场/蒙版/动效**）优先；冲突先说明再给替代。
5. **不编造**素材、BGM、画面内容或能力；不把"没看到"写成"看到了"。

> 编译器只校验语法与结构（见第七节）；以上五条由模型自己守，不靠事后拦截。

---

## 六、阶段与确认

- **2A 创作稿**：只写 `aj-proposal.md` §一/§二（§三 留空）：按第二节的两段纪律写 C1–C5，先把"让观众看到什么"想完整。
- **2B 施工图**：把承诺逐条落成 §三分镜表 + 落位对照 + spec 字段（源区间、滤镜/转场/动画、文字、音频、叠层），
  对一遍时长账与枚举名；落不了的写偏差四元组。
- **阶段三（编译）**：跑 `aj_run.py --build`，按六项结果修 spec —— **⛔ 不写 Python 兜底**。
- **custom 模式**（`aj-config.json` 的 `work_mode=custom`）：2B 结束**停下**，把 proposal/spec 给用户确认；
  用户回话后把 spec 的 `review_state` 改成 `approved` 再编译（未确认就跑 ⇒ 执行器 rc=2 拒绝）。
  **执行器只认调用方时钟**：调用方把最后一条真人消息登记在 `aj-intent.json`，`at` 必须晚于 proposal 的
  出现时间，否则 `review_state=approved` 一律当**模型自批**拒绝（`spec-review-pending`）——
  ⛔ 不许在用户没回话时自己填 `approved`；⛔ 用户确认后不许再改 proposal（改了就要重新确认）。

---

## 七、编译与结构校验（2026-11-20）

```powershell
# 干跑：只校验 + 编译到内存，不落草稿
python scripts/aj_run.py --build --dry
# 正式：校验 + 编译 + 落盘 + 结构六项
python scripts/aj_run.py --build
```

- **模型不写 Python**：spec 是唯一执行输入；编译器（`_build_draft_from_spec`）确定性建轨。
- 编译前 `_spec_problems` 查 schema / 素材引用 / 零长度 / 悬空（BGM 区间）/ 时间轴；
  落盘后 `_draft_json_problems` 复查草稿 JSON 的同一组结构项，另加 `draft_saved`。
- 六项 = `json` / `schema` / `materials` / `zero_length` / `dangling` / `timeline`；
  每项打印 `[AJ] check <name> ok|fail`，**全 ok 才算成功**。
- 退出码：`0` 成功；`1` 结构校验失败（按 fail 项改 spec）；`2` 执行器错误（看 stderr）。
- 时长轴校验：主轨片段首尾相接、总时长 = `duration_s`、草稿 `duration` = 主轨结束；
  容差 = max(50ms, 2 帧)。镜内 `text[]` 时间也按折算后镜头时长核对。
- **新字段（keyframes / transition / style）的拼写、值域、枚举错误走 `schema`**，⛔ 不新增 check 名；
  不写这些字段 ⇒ 行为与旧 spec 完全一致（常量帧、库默认转场时长、role 默认样式）。
- keyframes 的末帧语义（末点之后保持 / 外推）库文档未写死，`t` 一律按**镜内相对秒**落、末点钳到镜尾前 1ms；
  跨素材/变速的换算只在编译器一处做，模型按秒写即可。
- **⛔ 不要用 `Select-String` 把 `[AJ]` 行滤掉**，也不要改用其它方式自己拉草稿 —— 失败信息就在这些行里。

---

## 八、结构化修订：keep / cut / retime / restyle / reorder / retext / relayer（2026-11-20）

用户在**已有方案/草稿**上只改局部（“第三镜太长”“删掉结尾那镜”“这镜从第 2 秒开始”“把结尾那镜挪到开头”“标题改成…”“小窗缩小/换素材/挪位置”“全片删掉光晕/换高清”）时，⛔ 不要凭记忆手改 spec，
也⛔ 不要重新做一遍导演式规划；写一份 ops 文件交给执行器，只动点名的镜头：

```json
{"ops": [
  {"op": "keep",    "target": 3, "why": "用户确认保留"},
  {"op": "cut",     "target": 8, "why": "结尾太拖"},
  {"op": "retime",  "target": 5, "src_in": 1.5, "src_out": 4.0, "why": "只留中段"},
  {"op": "restyle", "target": 2, "effect": null, "transition_out": null,
   "anim": {"intro": "渐显"}, "why": "删掉光晕，入场只保留渐显"},
  {"op": "restyle", "target": "all", "filter": "高清", "why": "全片换高清滤镜"},
  {"op": "reorder", "target": 8, "to": 1, "why": "结尾镜头挪到开头"},
  {"op": "retext",  "target": 1, "text_index": 1, "content": "新的开场标题",
   "start_s": 0.5, "end_s": 3.0, "why": "标题改名并多停一点"},
  {"op": "relayer", "target": 1, "layer_index": 1, "material": "stock_travel_coast.mp4",
   "start_s": 1.0, "end_s": 4.0, "src_in": 2.0, "src_out": 5.0,
   "scale": 0.26, "position": [0.8, 0.7], "track": "画中画", "why": "小窗换素材并缩小"}
]}
```

```bash
python <aj-lib>/aj_rescan.py --revise-spec <会话目录>/aj-spec.json --ops <会话目录>/aj-ops.json
```

- `target` 必须是 spec 里真实存在的 `shots[].id` **原值**（spec 用数字 id 就写数字，别写 `S3`）；`retime` 的 `src_in`/`src_out` 是**秒**（数字），`src_out` 必须大于 `src_in`。
- `restyle` 只动效果层：`filter` / `effect` / `transition_out` 写真实枚举名或 `null`（`null` = 删掉；写了 `transition_out` 会连带清掉新的 `visual.transition` 键，两者二选一），`anim` 写 `{intro,outro,group}` 或 `null`（整块替换，并清掉旧 `animation`）。时间轴、文字、音频不动，也不重算时长。
- 没有 op 的新能力：`visual.crop/chroma/mix_mode/background/beauty`、`text[].font/effect/bubble/border/background/shadow`、`stickers[]`、`subtitles`、`globals.bgm.fade_*/effects`（以及 `visual.filter_intensity`）—— 用户要改这些 ⇒ 直接改 spec 对应字段后整体重跑 `--build`，⛔ 别硬塞进 restyle。
- `restyle` 的 `target` 可写 `all`（整片换/删同一项，例如全片删光晕）；其余 op 只认单个镜头 id。
- `reorder` 只改镜头顺序：`to` 是 **1 起**的新位置，范围 1–镜头数；不改源区间、文字、音频或总时长，转场/动画跟着镜头走。多条 reorder 按顺序执行，后一条的 `to` 以前一条的结果为准。
- `retext` 只改**已有**文字条：`text_index` 是 `shots[].text[]` 的 **1 起**序号；可给 `content`、`start_s`/`end_s`、`role`、`anim`（`{intro,outro,loop}` 或 `null`，整块替换）。`start_s`/`end_s` 按**成片时间轴**（不是镜内相对时间），必须 `0 <= start < end <= globals.duration_s`；不改画面/音频、不增删文字条数、不重算时长。
- `relayer` 只改**已有**画面层：`layer_index` 是 `shots[].layers[]` 的 **1 起**序号，只认 `pip`/`split`（文字层走 `retext`）；可给 `material`、`start_s`/`end_s`（**镜内相对时间**，成对给，且 `end_s` 不超该镜时长）、`src_in`/`src_out`（素材源秒，成对给）、`scale`、`position`、`track`、`type`、`reason`；不改主轨画面/文字/音频、不增删图层、不重算时长。
- 允许的操作只有这七个；`merge`/改调性族等**不在本版**，遇到就用提案说明后按一次新规划处理。
- 执行器会在 `cut`/`retime` 后按剩余镜头重算 `globals.duration_s`；`reorder`/`restyle`/`retext`/`relayer` 不重算；不许把所有镜头 `cut` 光。
- 修订后**不要自己改 ops 之外的内容**（例外：`cut`/`retime` 改了总时长、音乐窗口要跟着收放时，只允许同步改 `globals.bgm.out_s`）；随后照旧跑 `aj_run.py --build` 出草稿。
- 默认原地覆盖 spec；想先看结果加 `--no-write`（只打印修订后的 spec）。