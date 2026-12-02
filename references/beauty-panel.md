# 美颜 / 美型 / 美妆 / 美体 面板：名字 → 19 位 effect_id（本机剪映专业版实测快照）

> 查「美颜类名字 → 19 位 effect_id」用。**数据源是本机剪映真机缓存的 `rp.db`**，不是网上抄的清单。
> 用法见 §1 · 全表见 §2 · 复现与证据见 §3 · 诚实边界与未验证清单见 §4 · 表外用 §5。
> ⭐ **能力结论**（2026-10-21 用户逐条目视验收）：`type` 为 `figure` 的美颜素材挂到片段上后，
> **图片片段与视频片段都产生了可见的脸型 / 眼睛变化**（见 §1.1）。
> ⭐ **22 类（妆效 / `makeup`）也有目视验收的样本**：`中国妆` `7406181185690357027`（免费，强度 `value:100`）
> 在照片片段与视频片段上都有效果（见 §2.3 / §3.4）—— 但**这是唯一验过的妆效样本，其余 150 条未逐个验收**。

## 1. 怎么用（库没有美颜 API ⇒ 自己拼 `figure` 素材，挂到片段的 `extra_material_refs`）

> **spec 模式**：不用自己拼素材 —— 在 `visual.beauty[]`（或 `layers[j].beauty[]`）里写
> `{"effect_id": "<本节 19 位 id>", "effect_type": 20~24, "intensity": 0~100, "intensity_key"?, "adjust_name"?}`，
> 编译器按 §1.2 的键名规则拼 `figure` 素材并挂到片段上。下面的库级细节用来核对落盘 JSON。

库侧**没有**美颜入口：`add_beauty()` / `set_skin_tone()` 不存在，也没有对应枚举。
⇒ 正确做法是**自己拼一条 `type` 为 `figure` 的素材**，把它的 `id` 放进**目标片段的
`extra_material_refs`**，并且**在 `add_segment()` 之前挂好**（见 `SKILL.md` §0.4）。

```python
# 素材 JSON（本机实测最小的可用形态；字段名照抄，别自己起名）
mem = {"id": "<32 位 hex，自己生成，全局唯一>", "effect_id": "<本表里的 19 位 id>",
       "resource_id": "<同一个 19 位 id>", "type": "figure",
       "category_id": "<本表该分组表头的 category_id>",
       "item_effect_type": <该条的 effect_type：20 / 21 / 22 / 23 / 24>,
       "value": 1.0, "apply_target_type": 0,
       "intensity_key": "<本表该条给的键名>",
       "adjust_params": [{"name": "<见 §1.2>", "value": 100, "default_value": 0.0}]}

# 挂法：先拼好素材、挂到片段，再入轨
seg.extra_material_refs.append(mem['id'])
draft.add_segment(seg, "主轨道")
```

⭐ **已验证的一条**（留底明文见 §3）：`瘦脸` `7408078156944379136` + `大眼` `7408077108586515746`，
两条 `figure` 素材挂在同一张照片片段上，剪映里**脸型与眼睛肉眼可见地变了**。

### 1.1 强度怎么填（本机实见）

- 面板 `extra.slider_maxValue: 100` ⇒ 我们写 `value: 100`（**面板量纲 0..100**）。
- 包内 `config.json` 的 `composer_param` 是 **0..1**（`min_value` / `max_value`）——**两套量纲不一样，别混**。
- 实测：写 `100` 在照片与视频上都有效果。

### 1.2 ⚠️ 键名不许猜：`adjust_params[].name` 要跟着该条自己的键走

- `瘦脸`：`intensity_key` = `face_adjust_TotalFace`，`adjust_params` = `[{name: intensity, value: 100, default_value: 0.0}]`
- `大眼`：`intensity_key` = **`face_adjust`**，`adjust_params` = **`[{name: face_adjust, value: 100, default_value: 0.0}]`**

⇒ **不能一律写 `intensity`**。取法：以本表该条的 `intensity_key` 为准；表里带「（包）」或 `—` 时，
去 `%LOCALAPPDATA%\JianyingPro\User Data\Cache\effect\<19 位 id>\<md5>\config.json` 的
`effect.Link[].extra.composer_param[]` 里读 `key`（即本表该列）。

### 1.3 端到端闭环（美颜管道经剪映目视验收的一组）

| 草稿名 | 素材 | 画面 | 结果 |
|---|---|---|---|
| `AJ美颜照片_最大瘦脸大眼` | `1.png`（705x561 真 PNG，证件照式正脸女性） | 1920x1080 / 30fps / 4.00s，`clip.scale=1.0`、`transform=0` | ⭐ 脸型 / 眼睛可见地变了 |
| `AJ美颜照片_视频版最大瘦脸大眼` | 同一画面转成的 4s mp4 | 同上 | ⭐ 同样有可见效果 |

- 两份草稿里那两条 `figure` 素材**除自生成的 `id` 外逐字段相同**（照片版 `id` 分别 `94f2743dd46d49dc8b02d699f064396c` /
  `cd4abb92cb914b8e9c05fa70b0b5c5d1`，视频版 `1f748efe61414391a388d6beece5c52d` / `1e20aa536cb24ac89d8297997bc1dd82`）。
- 片段 `extra_material_refs` 共 **3** 条：1 条 `speed`（执行器补登记）+ 2 条 `figure`；**悬空引用 0**。

## 2. 名字 → effect_id 全表

共 **232** 条（唯一 19 位 id），按 5 个类目分组，组内按面板子类排列。

### 2.0 分组总览（先看这里）

| `effect_type` | 本表口径的 `category_id` | 是什么 | 条数 |
|---|---|---|---|
| 20 | `auto-beauty` | 美型（脸型 / 五官塑形） | **39** |
| 21 | `auto-beauty2` | 美颜（磨皮 / 美白 / 白牙 等皮肤项） | **11** |
| 22 | `makeup` | 美妆（妆效 / 套装） | **151** |
| 23 | `auto-beauty3` | 美体（身材塑形） | **15** |
| 24 | `manual-figure` | 智能 / 手动（剪映「一键美颜」面板那一组） | **16** |
| 合计 | | | **232** |

`category_id` 的实证程度**不一样，别一视同仁**：

- `20` → `auto-beauty`：**已实证**（留底草稿里那条素材的 `category_id` 就是 `auto-beauty`，且肉眼验收成功）。
- `21` → `auto-beauty2`：**已实证**（服务端类目 URL 的 key 就是 `auto-beauty2`，见 §3）。
- `22` → `makeup`、`23` → `auto-beauty3`、`24` → `manual-figure`：⚠️ **本机缓存里没有出现这三个字符串**（把两个 db 的
  全部响应体与 URL 都搜过，`auto-beauty3` / `manual-figure` / `_makeup_` **各 0 命中**）⇒ **沿用既有口径，未实证**。
  要写进草稿时优先用已实证的 20 / 21 两组；`22` 组已有样本 `中国妆` 目视验收（见 §2.3），23 / 24 组照写即可，
  但**未逐个验收的条目不要向用户承诺结果**。

> 表头里的 `免费` 来自 `common_attr.business_info.json_str` 的 `paid_type` 与 `extra.is_vip`；
> `强度` 来自 `extra.slider_minValue` / `slider_maxValue`（面板没给就是 `—`）。

⚠️ **22 类（美妆）的键名不在 `intensity_key` 里**：它的 `extra.beautify`（字符串型 JSON）长这样 ——

```text
{"resource":"a200161eb1676e2a59619a9c68c7e3b5","items":[{"doubleDirection":false,
 "min":0,"max":100,"value":80,"tag":"face_adjust_whole","name":"intensity"}]}
```

即键名在 `items[].tag`（本机 151 条里 150 条都是 `face_adjust_whole`），默认值 `value: 80`、量纲 `0..100`；
`resource` 就是包内那个 32 位 md5 目录名。⇒ **22 类的表里那一列是包内读来的，不是面板的 `intensity_key`。**

### 2.1 美型（脸型 / 五官塑形）（`effect_type=20`，`category_id` `auto-beauty`，共 39 条）

以下这条在本轮数据里没带面板子类（来源 URL 无子类 key）。

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 下颌线 | `7493863675460160807` | 会员 | `face_adjust_XiaHeXian` | 0~100 |

#### 面部（`category_resources.5913947` / `face`，13 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| V脸 | `7406181003699440931` | 会员 | `face_adjust_VFace` | 0~100 |
| 上庭 | `7408077538024574243` | 会员 | `face_adjust_upper_atrium` | -50~50 |
| 下巴长短 | `7408077033529527552` | 免费 | `face_adjust_Chin` | -50~50 |
| 下庭 | `7408077472211668276` | 会员 | `face_adjust_lower_atrium` | -50~50 |
| 下颌骨 | `7408077346814627107` | 会员 | `face_adjust_ZoomJawbone` | 0~100 |
| 中庭 | `7408077414187797794` | 会员 | `face_adjust_mid_atrium` | -50~50 |
| 发际线 | `7408076610852654371` | 会员 | `face_adjust_Forehead` | -50~50 |
| 小脸 | `7406181120506678580` | 会员 | `face_adjust_YouTaiFace` | 0~100 |
| 流畅脸 | `7408077026705280256` | 会员 | `face_adjust_lunkuopinghua` | — |
| 瘦脸 | `7408078156944379136` | 免费 | `face_adjust_TotalFace` | 0~100 |
| 短脸 | `7408076965246160163` | 免费 | `face_adjust_SmallFace` | 0~100 |
| 窄脸 | `7406181367068806415` | 会员 | `face_adjust_CutFace` | -50~50 |
| 颧骨 | `7408076852092357903` | 会员 | `face_adjust_ZoomCheekbone` | 0~100 |

#### 眼部（`category_resources.5913948` / `eyes`，5 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 大眼 | `7408077108586515746` | 免费 | `face_adjust`（包） | — |
| 开眼角 | `7408077213100166400` | 会员 | `face_adjust_inner_corner` | 0~100 |
| 眼倾斜 | `7406174970293849344` | 会员 | `face_adjust_EyeTilted` | -100~100 |
| 眼距 | `7408076875517480227` | 会员 | `face_adjust_EyeSpacing` | -50~50 |
| 眼高低 | `7408076872455654708` | 会员 | `face_adjust_MoveEye` | -50~50 |

#### 鼻子（`category_resources.5913949` / `nose`，8 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 小翘鼻 | `7406180734387359010` | 会员 | `face_adjust_XiaoQiaoBi` | 0~100 |
| 山根 | `7408077310651354402` | 会员 | `face_adjust_nose_root` | -50~50 |
| 瘦鼻 | `7408076752733359360` | 免费 | `face_adjust`（包） | — |
| 立体鼻 | `7406179927055273250` | 会员 | `face_adjust_MaShengNose` | 0~100 |
| 驼峰鼻 | `7406018149583310114` | 会员 | `face_adjust_TuoFengNose` | 0~100 |
| 鼻大小 | `7408077058544323874` | 会员 | `face_adjust_3DNose_Big` | -50~50 |
| 鼻梁 | `7408077224018005263` | 会员 | `face_adjust_nose_bridge` | -50~50 |
| 鼻高低 | `7408077050600262946` | 会员 | `face_adjust_nose_position` | -50~50 |

#### 嘴巴（`category_resources.5913950` / `mouth`，5 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 嘴倾斜 | `7406181636397616419` | 会员 | `face_adjust_MouthTilted` | -100~100 |
| 嘴大小 | `7408077448513998114` | 免费 | `face_adjust_ZoomMouth` | -50~50 |
| 嘴高低 | `7408076336658500864` | 会员 | `face_adjust_MoveMouth` | -50~50 |
| 微笑唇 | `7408077321175026944` | 会员 | `face_adjust_mouse_corner` | -50~50 |
| 笑容 | `7406174614939880704` | 会员 | `face_adjust_SmallFace` | -100~100 |

#### 眉毛（`category_resources.5913951` / `brow`，7 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 剑眉 | `7406181304087121192` | 会员 | `eyebrow_adjust_JianMei` | 0~100 |
| 柳叶眉 | `7406174757474848034` | 会员 | `eyebrow_adjust_LiuYe` | 0~100 |
| 流畅眉 | `7406174746829737231` | 会员 | `eyebrow_adjust_BiaoZhun` | 0~100 |
| 眉倾斜 | `7408077098339929384` | 会员 | `face_adjust_brow_tilt` | -50~50 |
| 眉峰 | `7408076485501701428` | 会员 | `face_adjust_brow_ridge` | -50~50 |
| 眉间距 | `7408076851651874088` | 会员 | `face_adjust_brow_distance` | -50~50 |
| 眉高低 | `7408076646399446306` | 会员 | `face_adjust_brow_position` | -50~50 |

### 2.2 美颜（磨皮 / 美白 / 白牙 等皮肤项）（`effect_type=21`，`category_id` `auto-beauty2`，共 11 条）

面板来源：`get_resources_by_category_id_*_auto-beauty2_*` + `*_skin_management_*`（见 §3）。

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 丰盈 | `7408076532146605312` | 会员 | `face_adjust_fuling` | — |
| 亮眼 | `7407779333319724340` | 会员 | `face_adjust_BrightEye` | — |
| 人脸框 | `7406173874112531752` | 免费 | — | — |
| 匀肤 | `7408077497142693135` | 会员 | `face_adjust_yunfu` | — |
| 清晰 | `7598460431144963366` | 限免 | `Clear_ALL` 等 2 个（包） | — |
| 白牙 | `7408077691880049960` | 免费 | — | — |
| 磨皮 | `7408076339699322112` | 免费 | `Smooth_ALL` 等 3 个（包） | — |
| 祛斑祛痘 | `7442228961163088434` | 会员 | — | — |
| 祛法令纹 | `7408077446257331471` | 会员 | `face_adjust_NasolabialFolds` | — |
| 祛黑眼圈 | `7408077132145937679` | 会员 | `face_adjust_Pouch` | — |
| 美白 | `7408076966164778255` | 免费 | — | — |

### 2.3 美妆（妆效 / 套装）（`effect_type=22`，`category_id` `makeup`，共 151 条）

> ⭐ **本组已有目视验收的样本**：`中国妆` `7406181185690357027`（免费，强度 `value:100`）—— 挂到照片片段与
> 视频片段上，剪映里**都出现了可见的妆效变化**（2026-10-21 用户目视）；草稿 `AJ妆效照片_中国妆最大` /
> `AJ妆效视频_中国妆最大`，对照稿 `AJ妆效照片_对照无美颜`，留底明文见 §3.4。
> ⛔ 表里**其余 150 条未逐个验收**，别把这一条的验收说成整组已验。

#### 套装（`category_resources.5913964` / `taozhuang`，55 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 90年代 | `7406175181615402280` | 会员 | `face_adjust_whole`（包） | — |
| doll感 | `7406181641258798388` | 免费 | `face_adjust_whole`（包） | — |
| 上镜韩妹 | `7406174048629165364` | 会员 | `face_adjust_whole`（包） | — |
| ⭐ 中国妆 | `7406181185690357027` | 免费 | `face_adjust_whole`（包） | — |
| 人形电脑 | `7406180028360281378` | 免费 | `face_adjust_whole`（包） | — |
| 元气 | `7406181648317844771` | 会员 | `face_adjust_whole`（包） | — |
| 兔兔妆 | `7406179674688163112` | 免费 | `face_adjust_whole`（包） | — |
| 冬日白开水 | `7406174256108719375` | 会员 | `face_adjust_whole`（包） | — |
| 冷感 | `7406181227415342336` | 免费 | `face_adjust_whole`（包） | — |
| 减龄妆 | `7406181043188796712` | 会员 | `face_adjust_whole`（包） | — |
| 初恋 | `7406180958421945640` | 免费 | `face_adjust_whole`（包） | — |
| 原生 | `7406180567638740258` | 会员 | `face_adjust_whole`（包） | — |
| 古早韩妆 | `7406181453064572212` | 会员 | `face_adjust_whole`（包） | — |
| 夏日桃桃 | `7406180455961136436` | 会员 | `face_adjust_whole`（包） | — |
| 夏日清透感 | `7406174064206826767` | 会员 | `face_adjust_whole`（包） | — |
| 夏日白开水 | `7406180115371101475` | 会员 | `face_adjust_whole`（包） | — |
| 奶杏 | `7406180241716071695` | 会员 | `face_adjust_whole`（包） | — |
| 学姐妆 | `7406181235665456436` | 免费 | `face_adjust_whole`（包） | — |
| 小烟熏 | `7408077199015726351` | 免费 | `face_adjust_whole`（包） | — |
| 小魔女 | `7406181364103449871` | 会员 | `face_adjust_whole`（包） | — |
| 微醺 | `7406173954416692532` | 会员 | `face_adjust_whole`（包） | — |
| 心动 | `7406174469707926819` | 免费 | `face_adjust_whole`（包） | — |
| 拜年妆 | `7406181031520259343` | 免费 | `face_adjust_whole`（包） | — |
| 新年开运妆 | `7406181359015808256` | 会员 | `face_adjust_whole`（包） | — |
| 无花果 | `7406181156770565428` | 会员 | `face_adjust_whole`（包） | — |
| 春日樱花妆 | `7406174577568517411` | 会员 | `face_adjust_whole`（包） | — |
| 柿柿如意 | `7406174795131260194` | 免费 | `face_adjust_whole`（包） | — |
| 橘子汽水 | `7406016931926379816` | 会员 | `face_adjust_whole`（包） | — |
| 氧气感 | `7406174119940721935` | 会员 | `face_adjust_whole`（包） | — |
| 派对微醺 | `7406174206645325056` | 会员 | `face_adjust_whole`（包） | — |
| 淡人妆 | `7406181345992379688` | 会员 | `face_adjust_whole`（包） | — |
| 淡妆公式 | `7406174852874341684` | 会员 | `face_adjust_whole`（包） | — |
| 淡盐系 | `7406173825450233122` | 会员 | `face_adjust_whole`（包） | — |
| 清透感 | `7406181505413713187` | 会员 | `face_adjust_whole`（包） | — |
| 热红酒 | `7406180529718037800` | 会员 | `face_adjust_whole`（包） | — |
| 猫系女友 | `7406174674402495759` | 会员 | `face_adjust_whole`（包） | — |
| 甜心芭比 | `7406173953661701411` | 免费 | `face_adjust_whole`（包） | — |
| 甜系白开水 | `7406181224902888738` | 会员 | `face_adjust_whole`（包） | — |
| 男友 | `7406180678133386548` | 免费 | `face_adjust_whole`（包） | — |
| 男生 | `7406180859033750824` | 免费 | `face_adjust_whole`（包） | — |
| 白开水 | `7406181272059596066` | 会员 | `face_adjust_whole`（包） | — |
| 白鹿好运妆 | `7406174013644426531` | 免费 | `face_adjust_whole`（包） | — |
| 盐系 | `7406180789513129250` | 会员 | `face_adjust_whole`（包） | — |
| 纯欲蝴蝶兰 | `7406173928936279336` | 会员 | `face_adjust_whole`（包） | — |
| 美拉德妆 | `7406180661783989539` | 会员 | `face_adjust_whole`（包） | — |
| 腮红大法 | `7406180976516205864` | 免费 | `face_adjust_whole`（包） | — |
| 芋泥啵啵 | `7408078020835118376` | 会员 | `face_adjust_whole`（包） | — |
| 芭蕾少女 | `7406180604204698895` | 会员 | `face_adjust_whole`（包） | — |
| 英气 | `7406181378557070627` | 免费 | `face_adjust_whole`（包） | — |
| 落日 | `7406181589526367522` | 免费 | `face_adjust_whole`（包） | — |
| 裸妆 | `7406181596337949967` | 会员 | `face_adjust_whole`（包） | — |
| 郁金香 | `7406180345395105064` | 会员 | `face_adjust_whole`（包） | — |
| 雀斑自由 | `7408077178895682831` | 免费 | `face_adjust_whole`（包） | — |
| 韩国学妹 | `7408077033378532608` | 免费 | `face_adjust_whole`（包） | — |
| 韩系蜜桃 | `7406180936083164431` | 会员 | `face_adjust_whole`（包） | — |

#### 口红（`category_resources.5913965` / `kouhong`，18 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| makeup-root | `7406180793103420724` | 免费 | `face_adjust_eyeshadow_test` 等 5 个（包） | — |
| 元气 | `7408077945408867619` | 免费 | `face_adjust_lip_yunranColorYQ` | — |
| 元气甜柚 | `7406174351718010146` | 会员 | `face_adjust_lip_yuanqitianyou` | — |
| 冰萃美式 | `7406180633006968064` | 会员 | `face_adjust_lip_bingcuimeishi` | — |
| 初美 | `7406181066823732515` | 会员 | `face_adjust_lip_chumei` | — |
| 南瓜糖 | `7407779576430038312` | 免费 | `face_adjust_lip_nanguatang` | — |
| 杏仁烤奶 | `7406181764923657507` | 会员 | `face_adjust_lip_xingrenkaonai` | — |
| 柔和粉 | `7408076694126365992` | 免费 | `face_adjust_lip_yunranColorRHF` | — |
| 烟粉 | `7406180518250712355` | 会员 | `face_adjust_lip_yanfen` | — |
| 珊瑚裸粉 | `7406181389613190435` | 会员 | `face_adjust_lip_shanhuluofen` | — |
| 电光蓝 | `7407780118225030440` | 免费 | `face_adjust_lip_dianguanglan` | — |
| 红宝石 | `7408077553891609896` | 免费 | `face_adjust_lip_wumianColorHBS` | — |
| 美杜莎 | `7407780451747646772` | 免费 | `face_adjust_lip_meidusha` | — |
| 脏南瓜 | `7408076250339740980` | 免费 | `face_adjust_lip_yunranColorZNG` | — |
| 自然裸色 | `7408076994463780111` | 会员 | `face_adjust_lip_yunranColorZRNS` | — |
| 草莓冰茶 | `7408077568752045347` | 会员 | `face_adjust_lip_yunranColorCMBC` | — |
| 费洛蒙 | `7407779701294452020` | 免费 | `face_adjust_lip_feiluomeng` | — |
| 魔女紫 | `7407778857819983104` | 免费 | `face_adjust_lip_monvzi` | — |

#### 腮红（`category_resources.5913966` / `saihong`，13 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 亮橘 | `7406181066823765263` | 免费 | `face_adjust_blusher_liangju` | — |
| 冰透芭乐 | `7406181385926446371` | 会员 | `face_adjust_blusher_danren` | — |
| 初美 | `7406181088818695459` | 会员 | `face_adjust_blusher_chumei` | — |
| 婴儿粉 | `7406180986888654120` | 会员 | `face_adjust_blusher_nuanhuang` | — |
| 春日橘 | `7406181476619832576` | 会员 | `face_adjust_blusher_chunriju` | — |
| 杏子 | `7406180665495964962` | 会员 | `face_adjust_blusher_xingzi` | — |
| 枪林蔷薇 | `7406180485614865716` | 会员 | `face_adjust_blusher_qiqnglinqiangwei` | — |
| 橡皮粉 | `7406180724149079330` | 会员 | `face_adjust_blusher_xiangpifen` | — |
| 燕麦奶茶 | `7406180832710266147` | 会员 | `face_adjust_blusher_yanmainaicha` | — |
| 粉桃 | `7406174928266906932` | 会员 | `face_adjust_blusher_fentao` | — |
| 荧光粉 | `7406180719233387811` | 免费 | `face_adjust_blusher_yingguangfen` | — |
| 薰衣草 | `7406180402202823988` | 免费 | `face_adjust_blusher_xunyicao` | — |
| 野莓粉 | `7406174410027175220` | 会员 | `face_adjust_blusher_yemeifen` | — |

#### 修容（`category_resources.5913967` / `xiurong`，10 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 小V脸 | `7406180342048115968` | 会员 | `face_adjust_stereo_xiaovlian` | — |
| 混血 | `7406181489412427060` | 免费 | `face_adjust_stereo_fajixian` | — |
| 盒鼻 | `7406174451949260084` | 会员 | `face_adjust_stereo_hebi` | — |
| 直鼻 | `7406180845658066228` | 会员 | `face_adjust_stereo_zhibi` | — |
| 立体 | `7406179915206348032` | 免费 | `face_adjust_stereo_liti` | — |
| 精致 | `7406174564343991586` | 会员 | `face_adjust_stereo_jingzhi` | — |
| 自然 | `7406181235799674127` | 会员 | `face_adjust_stereo_ziran` | — |
| 苹果肌 | `7406174968096001332` | 免费 | `face_adjust_stereo_pingguoji` | — |
| 韩系 | `7406174767792901416` | 会员 | `face_adjust_stereo_hanshi` | — |
| 饱满 | `7406180908216175887` | 会员 | `face_adjust_stereo_baoman` | — |

#### 卧蚕（`category_resources.5913968` / `wocan`，6 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 妈生 | `7406181438145580288` | 会员 | `face_adjust_eyemazing_masheng` | — |
| 娃娃 | `7406174836470435107` | 会员 | `face_adjust_eyemazing_wawa` | — |
| 校花 | `7406174769218997544` | 免费 | `face_adjust_eyemazing_xiaohua` | — |
| 桃花 | `7406173948041252131` | 免费 | `face_adjust_eyemazing_taohua` | — |
| 甜丧 | `7406180529726344463` | 免费 | `face_adjust_eyemazing_tiansang` | — |
| 自然 | `7406180908924996879` | 会员 | `face_adjust_eyemazing_ziran` | — |

#### 眉毛（`category_resources.5913969` / `meimao`，6 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 侠客眉 | `7406174539454909730` | 免费 | `face_adjust_brow_xiakemei` | — |
| 古韵眉 | `7406175039264951592` | 免费 | `face_adjust_brow_guyunmeifree` | — |
| 标准眉 | `7406180431730707727` | 会员 | `face_adjust_brow_biaozhunmei` | — |
| 淡颜眉 | `7406174445548719394` | 会员 | `face_adjust_brow_danyanmei` | — |
| 绒绒眉 | `7406174643247123746` | 会员 | `face_adjust_brow_rongrongmei` | — |
| 野生眉 | `7406181254669929763` | 会员 | `face_adjust_brow_yeshengmeiii` | — |

#### 睫毛（`category_resources.5913970` / `jiemao`，12 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 仙子毛 | `7408077315642576128` | 会员 | `face_adjust_eyelash_xianzimao3` | — |
| 太阳花 | `7406179901545483554` | 会员 | `face_adjust_eyelash_taiyanghua` | — |
| 妈生感 | `7408077756392672546` | 会员 | `face_adjust_eyelash_mashenggan` | — |
| 妈生感II | `7406175199361649920` | 会员 | `face_adjust_eyelash_mashengganer` | — |
| 娃娃睫 | `7406181070514720040` | 会员 | `face_adjust_eyelash_wawajie` | — |
| 小猫卷翘 | `7406174432668028175` | 会员 | `face_adjust_eyelash_xiaomaojuanqiao` | — |
| 欧美 | `7408077660934491427` | 免费 | `face_adjust_eyelash_oumei` | — |
| 洋娃娃 | `7406180523250289972` | 会员 | ` face_adjust_eyelash_yangwawa` | — |
| 盐系 | `7408077387772087586` | 免费 | `face_adjust_eyelash_yanxi` | — |
| 网感 | `7408077323980836111` | 免费 | `face_adjust_eyelash_wanggan` | — |
| 自然 | `7406181936772680960` | 会员 | `face_adjust_eyelash_ziranjiemao` | — |
| 野生 | `7408076560076442914` | 免费 | `face_adjust_eyelash_yesheng` | — |

#### 眼线（`category_resources.5913971` / `yanxian`，6 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 侠客 | `7406174026269199668` | 免费 | `face_adjust_eyeline_xiake` | — |
| 俏皮 | `7406179874521632035` | 会员 | `face_adjust_eyeline_qiaopi` | — |
| 厌世 | `7406174933820198196` | 免费 | `face_adjust_eyeline_yanshi` | — |
| 妩媚 | `7406180977199942947` | 会员 | `face_adjust_eyeline_wumei` | — |
| 小野猫 | `7406174561663782159` | 会员 | `face_adjust_eyeline_xiaoyemao` | — |
| 自然 | `7406174938438044943` | 会员 | `face_adjust_eyeline_ziran` | — |

#### 眼影（`category_resources.5913972` / `yanying`，8 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 低饱和灰 | `7408077018560073000` | 会员 | `face_adjust_eyeshadow_dibaohedu` | — |
| 大地棕 | `7408078015114054952` | 免费 | `face_adjust_eyeshadow_dadizhong` | — |
| 奶油粉棕 | `7408077575353814306` | 会员 | `face_adjust_eyeshadow_naiyoufenzhong` | — |
| 少女粉 | `7408077631049960744` | 免费 | `face_adjust_eyeshadow_shaonvfen` | — |
| 日常橘 | `7408076708705799464` | 免费 | `face_adjust_eyeshadow_richangju` | — |
| 氛围感 | `7406174590969449780` | 会员 | `face_adjust_eyeshadow_fenweigan` | — |
| 烟熏 | `7408076899777350927` | 免费 | `face_adjust_eyeshadow_yanxun` | — |
| 轮廓增强 | `7406181317001366824` | 会员 | `face_adjust_eyeshadow_lunkuojiaqiang` | — |

#### 美瞳（`category_resources.5913973` / `meitong`，5 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 原生 | `7406181207551069440` | 会员 | `face_adjust_pupil_yuansheng` | — |
| 欣欣子 | `7406174382676086050` | 会员 | `face_adjust_pupil_xinxinzi` | — |
| 水光黑 | `7406180417797229859` | 会员 | `face_adjust_pupil_shuiguanghei` | — |
| 海雾蓝 | `7406179526570560783` | 会员 | `face_adjust_pupil_haiwulan` | — |
| 猕猴桃 | `7406174828278877475` | 免费 | `face_adjust_pupil_mihoutao` | — |

#### 高光（`category_resources.5913974` / `gaoguang`，6 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 丰盈 | `7406174660452257024` | 会员 | `face_adjust_highlight_fengyin` | — |
| 水润 | `7406173887018323234` | 免费 | `face_adjust_highlight_shuirun` | — |
| 立体 | `7406174224722824500` | 会员 | `face_adjust_highlight_liti` | — |
| 美式甜心 | `7406175318072888576` | 免费 | `face_adjust_highlight_meishitianxin` | — |
| 自然 | `7406181043948064035` | 会员 | `face_adjust_highlight_ziran` | — |
| 高鼻梁 | `7406180402349624628` | 会员 | `face_adjust_highlight_gaobiliang` | — |

#### 雀斑（`category_resources.5913975` / `queban`，6 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 妈生雀斑 | `7406180858115263744` | 会员 | `face_adjust_mask_mashengqueban` | — |
| 幼态 | `7406180715752213760` | 免费 | `face_adjust_mask_youtai` | — |
| 晒伤 | `7406174488410262784` | 免费 | `face_adjust_mask_jipusaiqueban` | — |
| 泪痣 | `7406181380121529634` | 会员 | `face_adjust_mask_leizhi` | — |
| 纯欲 | `7406175201282592040` | 会员 | `face_adjust_mask_chunyu` | — |
| 雀斑自由 | `7406181065636728116` | 会员 | `face_adjust_mask_quebanziyou` | — |

### 2.4 美体（身材塑形）（`effect_type=23`，`category_id` `auto-beauty3`，共 15 条）

#### 全部（`category_resources.5913959` / `all`，15 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 丰胸 | `7406181069654887695` | 会员 | `body_adjust_SlimBreast` | -50~50 |
| 匀称 | `7675620798056484123` | 免费 | `natural_body_intensity` | 0~100 |
| 天鹅颈 | `7406180893372550415` | 会员 | `body_adjust_SwanNeck` | 0~100 |
| 宽肩 | `7406181056145050914` | 会员 | `body_adjust_WidenShoulderTest` | -50~50 |
| 小头 | `7408076932065152296` | 免费 | `body_adjust_SmallHead` | 0~100 |
| 瘦手臂 | `7406181270591524148` | 会员 | `body_adjust_SlimArm` | 0~100 |
| 瘦腰 | `7408076901228629300` | 免费 | `body_adjust_SlimWaist` | 0~100 |
| 瘦腿 | `7646267735386656027` | 免费 | `body_adjust_SlimLeg` | 0~100 |
| 瘦身 | `7408076848183250216` | 免费 | `body_adjust_SlimBody` | 0~100 |
| 直角肩 | `7406017976282942754` | 会员 | `body_adjust_OrthoShoulder` | 0~100 |
| 磨皮 | `7408077820116667700` | 免费 | `Smooth_ALL` 等 3 个（包） | — |
| 纤细 | `7675620818189077810` | 会员 | `slim_intensity` | 0~100 |
| 美白 | `7408028287785602319` | 免费 | — | — |
| 美胯 | `7406174942535929128` | 会员 | `body_adjust_SlimHip` | -50~50 |
| 长腿 | `7408076581794499875` | 免费 | `body_adjust_StretchLeg` | 0~100 |

### 2.5 智能 / 手动（剪映「一键美颜」面板那一组）（`effect_type=24`，`category_id` `manual-figure`，共 16 条）

#### 智能美颜（`category_resources.5913983` / `beauty`，6 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 大眼 | `7408076906219818274` | 免费 | — | — |
| 瘦脸 | `7408076684760550691` | 免费 | — | — |
| 瘦鼻 | `7408077163217292584` | 免费 | — | — |
| 白牙 | `7408077756111605044` | 免费 | — | — |
| 磨皮 | `7408076382099705128` | 免费 | — | — |
| 美白 | `7408076966890425615` | 免费 | — | — |

#### 智能美体（`category_resources.5913984` / `body`，4 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 小头 | `7408077173958954275` | 免费 | — | — |
| 瘦腰 | `7408076901236985103` | 免费 | — | — |
| 瘦身 | `7408077315294399796` | 免费 | — | — |
| 长腿 | `7408076652644732194` | 免费 | — | — |

#### 手动美体（`category_resources.5913985` / `manual_body`，3 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 拉长 | `7406180541361392896` | 免费 | — | — |
| 放大缩小 | `7406174489727339791` | 免费 | — | — |
| 瘦身瘦腿 | `7406017234474175796` | 免费 | — | — |

#### 手动美颜（`category_resources.5913986` / `manual_beauty`，3 条）

| 名字 | effect_id | 免费 | intensity_key | 强度 |
|---|---|---|---|---|
| 手动瘦脸 | `7408028088627465524` | 免费 | — | — |
| 手动磨皮 | `7447725847449965107` | 会员 | — | — |
| 祛斑祛痘 | `7456626609332687397` | 会员 | — | — |

> `intensity_key` 末尾带「（包）」= 面板这条没给，取自包内 `<md5>\config.json` 的 `composer_param`；
> `—` = 两边都没有（本轮 **167 / 232** 条能在本机包里读到 `composer_param`）。

### 2.6 同名不同 id（别按名字认，按 id 认）

同一个效果会在**不同面板里各有一条**（`effect_id` 与 `item_effect_type` 都不同）。本轮实测的重复名字：

| 名字 | 各面板的 id（`effect_type`） |
|---|---|
| 丰盈 | `7408076532146605312`（21） · `7406174660452257024`（22） |
| 元气 | `7406181648317844771`（22） · `7408077945408867619`（22） |
| 初美 | `7406181066823732515`（22） · `7406181088818695459`（22） |
| 原生 | `7406180567638740258`（22） · `7406181207551069440`（22） |
| 大眼 | `7408077108586515746`（20） · `7408076906219818274`（24） |
| 小头 | `7408076932065152296`（23） · `7408077173958954275`（24） |
| 瘦脸 | `7408078156944379136`（20） · `7408076684760550691`（24） |
| 瘦腰 | `7408076901228629300`（23） · `7408076901236985103`（24） |
| 瘦身 | `7408076848183250216`（23） · `7408077315294399796`（24） |
| 瘦鼻 | `7408076752733359360`（20） · `7408077163217292584`（24） |
| 白牙 | `7408077691880049960`（21） · `7408077756111605044`（24） |
| 盐系 | `7406180789513129250`（22） · `7408077387772087586`（22） |
| 磨皮 | `7408076339699322112`（21） · `7408077820116667700`（23） · `7408076382099705128`（24） |
| 祛斑祛痘 | `7442228961163088434`（21） · `7456626609332687397`（24） |
| 立体 | `7406174224722824500`（22） · `7406179915206348032`（22） |
| 美白 | `7408076966164778255`（21） · `7408028287785602319`（23） · `7408076966890425615`（24） |
| 自然 | `7406174938438044943`（22） · `7406180908924996879`（22） · `7406181043948064035`（22） · `7406181235799674127`（22） · `7406181936772680960`（22） |
| 长腿 | `7408076581794499875`（23） · `7408076652644732194`（24） |
| 雀斑自由 | `7406181065636728116`（22） · `7408077178895682831`（22） |

⇒ 例如 `磨皮` 在 21 / 23 / 24 各有一条、`美白` 与 `白牙` 在 21 与 24 各有一条 ——
**「美白 / 白牙 属 21 类」这种说法不成立**（`effects-index.md` 已同步更正）。

## 3. 复现与证据出处

**环境**：本机剪映专业版 **11.6.0.14552**；采集于 2026-10-21。

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'
# 只读打开（mode=ro + uri=True；先用 immutable=1 更保险，见 effects-index.md §5）
#   %LOCALAPPDATA%\JianyingPro\User Data\Cache\ressdk_db\14082182121838090066\rp.db   （http_cache 152 行）
#   %LOCALAPPDATA%\JianyingPro\User Data\Cache\ressdk_db\12698977543350378073\rp.db   （http_cache 145 行）
#   %LOCALAPPDATA%\JianyingPro\User Data\.jy-cli\db\ressdk_db\14695981039346656037\rp.db（http_cache 0 行）
# 表 http_cache：url 命中 + json.loads(response_body)，deep 展开后取 effect_type ∈ {20,21,22,23,24}
```

⛔ **按 URL 命中，不要按行号**（行号随剪映写入漂移；上一轮记的 `id` 读数本轮已变）。

### 3.1 ⚠️ 只扫 `get_panel_info_<hash>` 只有 220 条 —— 21 类在另一类 URL 里

| 扫法 | 唯一 id | 分布 |
|---|---|---|
| 只扫 `get_panel_info_<hash>` | 220 | 20:38 · 22:151 · 23:15 · 24:16（**21 类 0 条**） |
| 再加 `get_resources_by_category_id_<hash>_<类目>_jianyingpro_baidusem` | **232** | **20:39 · 21:11 · 22:151 · 23:15 · 24:16** |

⇒ **两类 URL 一起扫才是 232 条。** 21 类（美颜）全部出自 `get_resources_by_category_id_*`，
类目 key 只有：`auto-beauty2` · `skin_management` · `facial_features` · `face_shape`。

### 3.2 命中的 URL hash（本轮实测）

| 用途 | hash | URL 尾部 |
|---|---|---|
| 美型 20 | `0680532C527A495134840A8675C9081D` | `get_panel_info_…_get_all_resource_filter_paid_type_only_commercial0` |
| 美妆 22 | `C83B363395DF95EED1A7C87247A53828` | 同上 |
| 美体 23 | `E259EDCCB2C9E68D65740416B849155B` | 同上 |
| 手动 24 | `CC525E83E67B68B6F5A5A0BA0BC57D73` | 同上 |
| 美颜 21 类目 | `7132D068BA3779E2E1BAF8F1BA4F04B3` | `get_resources_by_category_id_…_auto-beauty2_…` |
| 皮肤管理 | `DF95500AC3F952644C0656C8D53C20AF` | `…_skin_management_…` |
| 五官细节 | `AC350B3EC9B791B02A63A5247F9A47BA` · `E2DC6FAFE5E1D62AA59977EF3E3A4C29` · `5AD058BE4802253159A0BCE25C7CABE5` · `4CE209B3F9DD9E06FE1B7884810D7221` | `…_facial_features_…` |
| 脸型 | `79A8ED49D3D3CA1385EB9E22D73AE599` | `…_face_shape_…` |

### 3.3 字段在哪（照这个位置取，别猜）

| 想要的 | 位置 |
|---|---|
| 名字 / id / 类型 | `common_attr.title` · `common_attr.effect_id` · `common_attr.effect_type` |
| 强度键 / 上下限（20 / 21 / 23 / 24） | `common_attr.extra`（**字符串型 JSON**）的 `intensity_key` · `slider_minValue` · `slider_maxValue` |
| 强度键 / 上下限（22 美妆） | `common_attr.extra.beautify`（**字符串型 JSON**）的 `items[].tag` · `value` · `min` · `max`；`resource` = 包内 md5 目录名 |
| 互斥组（22 美妆） | `common_attr.extra.exclusion_group`（**字符串型 JSON 数组**，列出与它互斥的 11 个键） |
| 同名字段副本 | `common_attr.biz_extra`（也是字符串型 JSON，键与 `extra` 基本一致） |
| 免费性 | `common_attr.business_info.json_str`（**字符串型 JSON**）的 `paid_type` / `is_vip`；`extra.is_vip` 同值 |
| 面板子类 | 条目 JSON 路径里的 `data.category_resources.<category_id>`；`category_id` 到名字的映射在 `data.categories[]` |

⚠️ `common_attr` 里**没有** `item_effect_type` 字段（本轮 232 条 0 命中；全库只有别的面板出现过）
⇒ 草稿素材里的 `item_effect_type` **等于该条的 `effect_type`**（`瘦脸` 那条已实证：`effect_type=20` ⇒ `item_effect_type=20`）。

⛔ 反过来，**草稿里那套字段名在包内 0 命中**（本轮把 232 条对应的 8,130 个包内文件全扫过）：
`intensity_key` · `formula_id` · `face_adjust_params` · `exclusion_group` · `algorithm_artifact_path` ·
`enable_skin_tone_correction` —— **各 0 次**。包内只有 `composer_param`（168 次命中）。⇒ **不许拿草稿字段名去包里找值**。
⚠️ 顺带：`formula_id` / `face_adjust_params` / `enable_skin_tone_correction` / `algorithm_artifact_path`
在**面板数据里也 0 命中** ⇒ 它们只在草稿格式里存在（本轮**全部留空**写进草稿，实测有效果）。

### 3.4 留底明文与草稿

| 项 | 值 |
|---|---|
| 留底明文 | `out\draft_content-AJ美颜照片_最大瘦脸大眼.json`（10,956 B，sha256 `75DAEE386F6CCC2C…`） |
| 同源备份 | `.dlp-convert-backup\20261021-150941-drafts\AJ美颜照片_最大瘦脸大眼\draft_content.json` —— 与留底**逐字节一致** |
| 视频版留底 | `out\draft_content-AJ美颜照片_视频版最大瘦脸大眼.json`（11,019 B，sha256 `FAFB856D4B6E6ADD…`） |
| 对照留底 | `out\draft_content-AJ美颜照片_对照无美颜.json`（7,349 B，sha256 `223DC77BF52A9C77…`） |
| ⭐ 妆效照片版留底 | `out\draft_content-AJ妆效照片_中国妆最大.json`（9,647 B，sha256 `A2C4C456A09E0F17…`） |
| ⭐ 妆效视频版留底 | `out\draft_content-AJ妆效视频_中国妆最大.json`（9,731 B，sha256 `2622F5095620948E…`） |
| ⭐ 妆效对照留底 | `out\draft_content-AJ妆效照片_对照无美颜.json`（7,349 B，sha256 `91EE0610F406DFAC…`） |

⚠️ 那三份草稿**活动目录里的副本本轮已不在** `JianyingPro Drafts\` 下（只剩 `AJ美颜照片_对照无美颜`）——
所以**要复现请用留底明文 + `.dlp-convert-backup` 里的同源副本**，两者本轮比对**逐字节一致**。
⭐ 妆效那三份草稿不同：本轮它们在剪映「本地草稿」列表里**都在**（三张缩略图用户都看到了）。

## 4. ⚠️ 诚实边界（读这张表之前先看）

- **一次快照，不是全集**：232 条是 2026-10-21 本机缓存的读数。剪映更新 / 面板改版后要重跑 §3。
- **会员项也能写进草稿**：表里 `免费` 列只说明商业属性，**不表示会员项写进去就无效**（本轮未逐条验证）。
- **经过剪映目视验收的目前只有 3 条**：§1.3 的 `瘦脸` + `大眼`，以及 §2.3 的妆效样本 `中国妆`。
  表里其余 229 条只到「能挖出 id + 本机缓存里有对应条目 / 资源包」级，**未逐条目视**。
- ⭐ **妆效（`22` / `makeup`）已有 1 个目视验收的样本**：`中国妆` `7406181185690357027`（免费，强度 `value:100`）——
  照片片段与视频片段在剪映里**都出现了可见的妆效变化**（草稿 `AJ妆效照片_中国妆最大` / `AJ妆效视频_中国妆最大`，
  对照稿 `AJ妆效照片_对照无美颜`；留底见 §3.4）⇒ ⛔ **只证明这一个样本 + 强度最大可用**：
  **其余 150 条妆效未逐个验收、非极值强度也未验**，这些不要向用户承诺结果。
- ⚠️ **仍未验收的类目**：`21` / `23` / `24`（共 42 条）**一条都没目视验收过**；`22` 组只验了 1 条（见上一条）。
- **强度上下限只在面板给了才可靠**：表里 `强度` 为 `—` 的那些，量纲要按 §1.2 从包内 `composer_param` 读。
- ⚠️ **早前「几条视频草稿看不出变化」的读数已被复核推翻**：`AJ美颜实测_最大瘦脸` / `AJ美颜实测_最大美型组合`
  当时手持看动态画面说「看不出来」，后来同一套素材改成**静态图片 A/B + 同一画面转 mp4** 后
  **都看出来了** ⇒ 那是**观察方法**的问题（手持、动态画面、来回切不方便），**不是这类素材用不了**。
  同理，**用户的一次目视结论也可能不准** ⇒ 凡要写进说明书的「行 / 不行」结论，建议先用**静态图片 A/B** 复核一次再落笔。

**未验证清单（明确列出来，别当成已验证）**：

1. `22` / `23` / `24` 三个分组的 `category_id` 字符串（`makeup` / `auto-beauty3` / `manual-figure`）在缓存里查无实据。
2. 妆效（`22`）除样本 `中国妆` 外的 **150 条**是否都有可见效果 —— **未逐个验收**。
3. 除 `瘦脸` / `大眼` / `中国妆` 外的 229 条，挂上去是否都有可见效果。
4. `value` 与 `adjust_params[].value` 之间在**非极值**（不是 0 / 100）时是否线性对应。
5. `apply_target_type` 的其他取值（本轮只用过 `0`）。
6. 同一片段挂多条同类素材（如两条 `瘦脸`）的行为。
7. 素材字段里那些空默认项（`algorithm_artifact_path` / `formula_id` / `face_adjust_params` /
   `enable_skin_tone_correction` 等）到底会不会影响渲染 —— 本轮**全部留空且有效果**，但它们是否是必需项**未验证**。

## 5. ⭐ 本表仅供参考，**不是白名单**

- 表里没有的美颜效果**不代表本机用不了**：面板会随版本 / 商业策略变化。
- **正确做法**：让用户**在剪映里用一次**那个效果（点一下就会拉取资源、包落到
  `%LOCALAPPDATA%\JianyingPro\User Data\Cache\effect\<19 位 id>\<md5>\`），
  **再从缓存里把那个 19 位 id 与包内 `composer_param` 的 key 挖出来** ⇒ 包内文件形态与判据见 `effects-index.md` §7。
- ⛔ **绝不凭名字自己编 19 位 id**（无效 id 的失败形态见 `effects-index.md` §0：花字连文字本体一起消失、贴纸整段空白）。
