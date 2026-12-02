---
name: jianying-draft-compiler
description: 用自然语言驱动剪映专业版自动剪辑。扫描一个素材文件夹得到可读的事实表，先写创作稿（承诺块）再写施工图 aj-spec.json，由确定性编译器生成剪映草稿并做结构校验。当用户说"用这些素材剪一条 20 秒 vlog / 卡点视频 / 口播带字幕 / 宣传片""帮我把这个文件夹剪成一条片子""按这个样片的感觉剪"时使用；Windows + 剪映专业版 + pyJianYingDraft 0.3.0。
---

# 剪映自动剪辑（工作流 + 执行器）

把用户的自然语言剪辑需求变成**剪映专业版草稿**：你不写 Python，只写两份文件——
创作稿 `aj-proposal.md`（人读）与施工图 `aj-spec.json`（机器读），由本 Skill 自带的
确定性编译器 `scripts/aj_run.py` 生成草稿并做六项结构校验。

**核心纪律：素材数字只从事实表取；先写承诺（观众看到什么），再落 spec 字段；一轮干跑、一轮正式。**

## 0. 环境

| 项 | 要求 |
|---|---|
| 系统 | Windows 10/11（剪映专业版只有 Windows/macOS；本执行器目前只支持 Windows） |
| 剪映 | 已安装剪映专业版（需要它的 `ffmpeg.exe` 与草稿目录） |
| Python | 3.9+，装依赖：`pip install pyJianYingDraft==0.3.0 numpy pillow` |
| 本 Skill | 目录里自带 `scripts/`（编译器/探针/校验）与 `references/`（规范与枚举表） |

草稿目录默认从剪映自己的设置读取；读不到或想指定别处，就设环境变量 `AJ_DRAFT_ROOT`。
事实文件路径必须让执行器知道：设 `AJ_FACTS` 指向 `aj-facts.json`（或所有命令都显式 `--facts`）。

```powershell
$env:AJ_FACTS = "$PWD\.aj\aj-facts.json"      # 本工作区的事实文件
# 可选：$env:AJ_DRAFT_ROOT = "D:\JianyingDrafts"     # 不设则读剪映设置
```

## 1. 工作区约定

```
<工作区>/
├── .aj/aj-facts.json     # 素材事实（由 rescan 生成；缓存/帧/锁也都落在这里）
├── aj-proposal.md        # 创作稿（四节：主张 / 规划+承诺块+承载位表 / 分镜表 / 不确定）
├── aj-spec.json          # 施工图（编译器唯一输入；必须与事实文件同目录）
└── <素材文件…>            # 用户给的素材（也可在别的目录，用 --in 指定）
```

## 2. 六步流程

```
① 扫描素材 → ② 创作稿·承诺（闸一） → ③ 承载位表 + spec（闸二）
→ ④ --build --dry 干跑 → ⑤ --build 正式 → ⑥ 交付
```

### ① 扫描素材（一次性）

```powershell
python scripts/aj_rescan.py "<素材夹>" --facts .aj\aj-facts.json     # 建事实（增量）
python scripts/aj_rescan.py --materials --facts .aj\aj-facts.json    # 看素材摊平表
```

- 素材增删改名后**先重扫再写 spec**；spec 只认事实里的素材名。
- 摊平表列：`name | kind | 时长 | 宽x高 | 亮度 | 清晰 | 运动/s | 高光N/切点N/节拍N/静音N`。
  运动/亮度/清晰/高光**只有视频有**，音频只有节拍。
- 需要分级（画幅/读图许可/该看的关键帧）时：`python scripts/aj_rescan.py --grade "<用户原话>"`。
- 需要口播字幕/按话剪时：先 `python scripts/aj_rescan.py --speech --facts .aj\aj-facts.json`
  （需要 `AJ_ASR_URL`；未配置则跳过，见 `references/speech.md`）。
- ⛔ 不要读 `aj-facts.json` 原文（大且容易解错）；用 `--materials` 和按需 `--json` 小查询。

### ② 创作稿 · 承诺块（闸一）

按 `references/spec-template.md` 写 `aj-proposal.md` §一/§二：先想"让观众看到什么"，
写成 3–5 条承诺，**每条三行，不许省结构**：

```
C1 开场裂开
- 意图：观众第一眼就知道「这一天可以被倒着看」，不靠字幕解释。
- 可观察后果：0.00–2.00s 画面被一条竖直分界分成两半，左右互为反像；分界各让开 20% 画幅。
- 验收：播放前 2 秒能看见画面"裂开"并向两侧让开；全程无文字。
```

- 可观察后果三要素：`[时间或镜号]` + `[可指认的画面/声音变化]` + `[数量]`，缺一不合格。
- 承诺正文**零手法名**（滤镜/转场/动画/蒙版/特效的枚举名）、**零 spec 字段名**；只能用枚举名说清的承诺 = 还没想清楚。
- 通用句不算（"画面有冲击力""节奏明快"）—— 换个片子照样能用。
- 可计算断言（N 倍 / N 秒内 / 共 N 处 / 直到片尾）先拿分镜时长与 spec 实际值**换算过**再写（0.60s 的前后镜是 1.30s ⇒ 2.2 倍，写"三倍以上"不合格）。
- 5 条不是配额：允许合并、允许写"不做"，但留下的三行不许省。

### ③ 承载位表 + spec（闸二）

1. 在 §二 末尾写**承载位表**（先于 spec 存在）：

   | 承诺 | 承载位（spec 字段） | shot | 时间窗 | 兑现/近似 |
   |---|---|---|---|---|

   - 承载位列**只写 spec 字段名**：`visual.filter/filter_intensity/effect/anim/mask/fade/speed/adjust/keyframes/
     transition/flip/crop/chroma/mix_mode/background/beauty`、`layers[]`、`text[]`（含 `font/effect/bubble/
     border/background/shadow`）、`stickers[]`、`subtitles`、`audio`、`globals.bgm`（含 `fade_in_s/fade_out_s/effects`）；
     写"镜面滑动"这类手法名的不算。
   - 每行绑 shot id + 时间窗；全片级写 `all` + 时间段。
   - 写不出承载位 ⇒ 承诺不可执行 ⇒ 回写承诺块（标「补记」），⛔ 在 spec 里发明。
   - 近似要写差在哪，⛔ 写"效果相近"。
2. 再写 §三分镜表 + `aj-spec.json`（放在事实文件同目录，名字必须是 `aj-spec.json`）。
   字段与值域的唯一规范：`references/spec-template.md` §三（**写之前读一次**，不要凭记忆造字段）。
   最常错的三条：
   - `globals.canvas` 按**入轨素材**画幅（竖素材别配横画布）；
   - `globals.bgm.mode` ∈ `none/local/material`（`local` = 剪映本机曲库名；`material` = 素材夹文件，可指向带音轨的视频）；
   - 各镜 `(src_out - src_in) / visual.speed` 之和 = `globals.duration_s`。
3. 查真实枚举名（滤镜/特效/转场/动画/文字动效/蒙版/混合模式/字体）：`references/enums-quickref.md`、
   `references/semantic-tags.md`。名字错了 `schema` 会报错并给出最接近的真名，照它改。
4. 抠像/混合/画布填充/裁切/美颜/贴纸/花字/气泡/字幕/BGM 音效：字段与值域在 `references/spec-template.md`
   §三（新增行）；18 位以上资源 id 只从参考表或用户处取，⛔ 不猜不编。

**交付前自检（两闸）**：
1. 每条承诺都有 `可观察后果：` 一行？三要素齐？
2. 承诺正文里有枚举名或 spec 字段名？有 ⇒ 重写。
3. 承载位表先于 spec？每条承诺 ≥1 行？
4. spec 里每个非 null 执行字段都能回指承载位表一行？孤儿 ≤1 并写原因？
5. 可计算断言换算过吗？

### ④ 干跑

```powershell
python scripts/aj_run.py --build --dry     # 只校验 + 编译到内存，不落草稿
```

### ⑤ 正式编译

```powershell
python scripts/aj_run.py --build           # 落盘 + 六项结构校验
```

退出码：`0` 成功 / `1` spec 或结构不合规（看 `[AJ] check` 非 ok 项的 detail 改 spec）/ `2` 执行器自身错误。

### ⑥ 交付

照抄 `[AJ] draft name=… folder=…` 与 `[AJ] film` / `[AJ] motion` 的实际值，报告草稿名、段数/时长、
用了什么手法。⛔ 不写"预览版/首款/联系方式"；⛔ 不说"覆盖了旧草稿"（重名会自动加 `_vN`）。

## 3. 执行器输出怎么读

- 六项检查：`json` / `schema` / `materials` / `zero_length` / `dangling` / `timeline`（+ `draft_saved`），
  每项一行 `[AJ] check name=… status=ok|FAIL`。**全 ok 才算完**；FAIL 时按 detail 改 spec，⛔ 不改检查、不新增检查名。
- `[AJ] result value=ok|fail reason=…`：`checks-failed` 改 spec；`check-crashed` 是检查自己崩了。
- `[AJ] warn` 是**建议/降级**，不影响 rc（草稿已落盘）。常见码见
  `references/enums-quickref.md` 文末「执行器 warn 码速查」。
- ⛔ **跑完别过滤 `[AJ]` 行**（`Select-String` / `grep` / `Where-Object` 都算）：真机实测过滤会把
  `[AJ] film` 与 `warn value=no-op`（= 这份草稿一个字没变）一起滤掉，导致白跑。
- 判断某条 warn 是误报时，在回答里说明理由然后继续；⛔ 为消一条提示反复重跑。
- ⛔ 别读 `scripts/*.py` 源码找修法：warn / FAIL 的 detail 文案本身就是修法。

## 4. 执行铁律

| 铁律 | 原因 |
|---|---|
| 只写 `aj-proposal.md` + `aj-spec.json`，⛔ 不写 Python 脚本 | 编译器确定性建轨；手写脚本是不再使用的旧路径 |
| 先创作稿，再施工图 | 只写在散文里的决定不会被编译 ⇒ 视为不会执行；不一致以 spec 为准 |
| 素材数字只从事实表取 | ⛔ 不猜素材名/时长/节拍；不编造画面内容 |
| 素材名与时间只写真值 | 不在事实里或越界 ⇒ `materials` 直接报错 |
| 时长账要平 | 拍点细分写在镜内（切成更多 shot），⛔ 留少数镜头靠想象补满 |
| 枚举名只写真实名字 | 查 `enums-quickref.md` / `semantic-tags.md`，⛔ 不猜、不编 |
| 一轮干跑，一轮正式 | 不逐轮试错；不因一条提示性 warn 反复重跑 |
| 交付克制 | 照抄实际值；官方语气；不写"预览版/首款/联系方式" |

## 5. 审美与能力边界（速查）

- 默认**高清偏暖、清晰优先**；⛔ 糊滤镜、冷调压暗成灰片。
- 违禁手法（用户点名除外）：闪白、爆闪、抖动、震动、放大镜。
- 特效/转场**不设全片数量上限**，但要主次分明、强度低档起步；⛔ 每刀换花样。
- 色彩基线 + 例外（⛔ 逐段滤镜拼盘）；转场 ≤2 族；文字/字幕用户没要求不生成。
- 创作归模型：⛔ 套用固定配方/风格模板/填空槽位；先全局承诺，再逐镜落位。
- 能做：裁切/缩放/位置、亮度/对比度/饱和度（整段或关键帧）、滤镜/特效、画面动画（入场/出场/组合）、
  静态蒙版、文字+文字动效、转场、原声/BGM、音量/淡入淡出、变速、镜像翻转、画中画/分屏、节拍对齐、
  **色度抠图、混合模式、画布背景填充（模糊/纯色）、画面裁切、美颜/美型（`figure`）、贴纸、花字（文字效果）、
  气泡、导入 SRT 字幕、BGM 淡入淡出＋场景音/音色/声音成曲**（spec 字段见 `references/spec-template.md`）。
- 做不到：锐化/色温/高光/阴影/褪色/暗角/颗粒、蒙版移动/蒙版动画/蒙版转场、TTS 配音、导出视频、自定义字体文件。
- 贴纸/花字/气泡/美颜的 id **只能来自 `references/` 参考表或用户明确给出**（⛔ 不猜不编）：
  花字 id 无效 ⇒ 文字连本体一起消失；贴纸资源包未落盘 ⇒ 剪映联网下载或整段空白。字体用库内置名（`FontType`）。
- 需求里"调色/氛围"落到**能力内**的手段（滤镜+亮度/对比度/饱和关键帧），做不到的部分要明说，⛔ 假装做了。

## 6. 常见失败与修复

| 现象 | 原因 | 修法 |
|---|---|---|
| `[AJ] result value=fail reason=spec-review-pending` | custom 模式下 spec 未获用户确认 | 等用户回话后再编译；⛔ 自己填 `approved` 无效 |
| `schema` FAIL | 字段拼错/值域超界/枚举名不存在 | 看 detail 里"最接近的真名"或字段路径，改 spec |
| `materials` FAIL | 素材名不在事实里 / `src_out` 超过素材时长 | 用事实里的 `name` 和真实时长 |
| `timeline` FAIL | 镜头总时长 ≠ `duration_s` | 按 `(src_out-src_in)/speed` 重新配平 |
| `dangling` FAIL | 引用了不存在的素材/区间（常见 BGM `out_s` 超长） | BGM 的 `out_s` ≤ 音乐素材本身时长 |
| 草稿名带 `_vN` | 有同名草稿 | 正常：汇报实际名字，⛔ 说"已覆盖" |
| `[AJ] warn value=draft-folder-unresolved` | 找不到剪映草稿目录 | 设 `AJ_DRAFT_ROOT` 指向真实草稿根目录 |
| `pyJianYingDraft-missing` | 依赖没装 | `pip install pyJianYingDraft==0.3.0 numpy pillow` |

## 7. 参考文档（按需读，不要整读大表）

| 文件 | 什么时候读 |
|---|---|
| `references/spec-template.md` | 写 proposal / spec 前必读；字段约束、修订操作（keep/cut/retime/restyle/reorder/retext/relayer） |
| `references/enums-quickref.md` | 查枚举真名、轨道约定、执行器 warn 码 |
| `references/semantic-tags.md` | 用户说人话（"温暖一点""利落一点"）→ 真实枚举名 |
| `references/api-quickref.md` | 需要精确 API 签名（字段级不确定时） |
| `references/effects-index.md` | 贴纸/花字/气泡的 resource_id 查找方法与证据级别（写 `stickers[]` / `text[].effect` / `text[].bubble` 前读） |
| `references/beauty-panel.md` / `bubble-panel.md` / `stickers-panel.md` / `huazi-panel.md` | 对应面板的全量资源表：美颜写 `visual.beauty[]`，气泡写 `text[].bubble`，贴纸写 `stickers[].resource_id`，花字写 `text[].effect` |
| `references/rare-steps.md` | 蒙版/抠图/混合模式/字幕/贴纸的**库级细节与坑**（spec 字段怎么写以 `spec-template.md` 为准） |
| `references/tone-families.md` / `genres.md` / `categories.md` / `recipes.md` | 调性族、内容类型规约、手法组合起点（只作参考，不是模板） |
| `references/speech.md` | 有口播/要字幕时：怎么读 `speech`、`import_srt`、隐私边界 |
| `references/skill-details.md` | 冷门细则（资源可用性判定、异常类型、库校验范围） |

## 8. 修订已有草稿（不改创意，只改点名的镜）

```powershell
python scripts/aj_rescan.py --revise-spec aj-spec.json --ops ops.json   # 原地写；加 --no-write 只看
```

`ops.json` 支持 `keep/cut/retime/restyle/reorder/retext/relayer`，只动点名的镜头；
改完再 `--build`。详细字段见 `references/spec-template.md` §八。