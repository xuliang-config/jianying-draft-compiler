"""约束校验：把 SKILL.md 里的 assert 搬成调用方侧代码。

⚠️ 这些校验**不再依赖模型照抄** —— 由 `aj_run.py` 统一调用，
所以模型漏抄 assert 的脚本照样会被查出问题（这是 D8 代码层的核心价值）。

两类静默失败：
  · 悬空引用   —— 素材挂在了 `add_segment()` 之后（§0.4），静默丢弃
  · 零长度片段 —— 时长漏写单位或写 `"auto"`，`tim()` 静默返回 0（§22）
  · 忘了 save()  —— 内存里草稿完全正常、磁盘上却什么都没有（check_draft_saved）

两者都是「脚本 rc=0、草稿照常保存」，所以必须在同一次运行里暴露。

⛔ 设计铁律：**任何一条检查都不许让整轮判定消失**。
  · 每个检查自己必须用防御式取值（`getattr(x, "attr", None) or []`），
    因为片段类型各不相同（`EffectSegment` 就没有 `extra_material_refs`）；
  · `aj_run.py` 对每个检查单独 try/except，崩了只标该检查 error，**继续跑后面的**，
    并且最终判定行**必定**输出。否则一次 AttributeError 就会连带丢掉其它所有检查。
"""
import ast
import copy
import hashlib
import json
import os
import re
import sys
import time

# 别在随包目录里留 __pycache__（verify-aj-lib.mjs 只许 6 个 .py）
sys.dont_write_bytecode = True
from pathlib import Path


# ── 悬空引用的「归属」标注（§23.105 A2，2026-10-23）────────────────────────────
# 真机 16 分钟取证：`dangling_refs=[…]` 只给一串 32 位 id，模型看不出这些 id 属于**哪一类**素材，
# 于是把「变速素材已被执行器自动补登记 ⇒ 不用改」误当成「悬空引用不用管」，去改错东西。
# ⇒ 每条悬空引用都标出「哪个轨道的哪个片段（片段类别）· 归属=哪类素材」。
# ⛔ 这两张表**只**用于措辞，不参与判定：认不出来就照实说「未识别」，判定仍旧只看下面的 `known` 自省集合。
_SEGMENT_KINDS = {
    "VideoSegment": "视频片段",
    "ImageSegment": "图片片段",
    "AudioSegment": "音频片段",
    "TextSegment": "文字片段",
    "StickerSegment": "贴纸片段",
    "EffectSegment": "特效片段",
    "FilterSegment": "滤镜片段",
}

_MATERIAL_KINDS = {
    "speed": "变速素材",
    "transition": "转场素材",
    "filters": "滤镜素材",
    "animations": "动画素材",
    "animations_instance": "动画素材",
    "background_filling": "背景填充素材",
    "mask": "蒙版素材",
    "mix_modes": "混合模式素材",
    "chroma": "抠像素材",
    "fade": "音频淡化素材",
    "video_effect": "画面特效素材",
    "effects": "特效素材",
    "bubble": "文字气泡素材",
    "figure": "美颜(figure)素材",
}


def _segment_kind(seg) -> str:
    """片段类别（视频/音频/文字/贴纸/特效…）。自省类名，⛔ 不枚举类型判断。"""
    name = type(seg).__name__
    return _SEGMENT_KINDS.get(name, name)


def _value_holds_ref(value, ref: str) -> bool:
    """这个属性值里是否装着 `ref`（同样的自省口径：逐个字符串值比对，⛔ 不写死 id 字段名）。"""
    if isinstance(value, str):
        return value == ref
    if getattr(value, "global_id", None) == ref:
        return True
    try:
        return any(v == ref for v in vars(value).values() if isinstance(v, str))
    except Exception:                                               # noqa: BLE001
        return False


def _ref_owner(seg, ref: str) -> str:
    """这个悬空 id 挂在片段的**哪个属性**上 ⇒ 说出它归属哪类素材。

    ⚠️ 只做归属标注：认不出来返回空串，**绝不**影响判定（判定只看 `known`）。认不出来时
    上面的 `where` 会照实写「未识别」——「说不出是哪类」与「不是悬空」是两件事，不许混。

    ⚠️ 动画素材在库里存成 `animations_instance`（`SegmentAnimations.animation_id`），
    所以这里**不能只看 `global_id`** —— 那样文字动画会被误标成「未识别」。
    """
    try:
        items = [(k, v) for k, v in vars(seg).items() if k != "extra_material_refs"]
    except Exception:                                               # noqa: BLE001
        return ""
    # 归属明确的属性先认（同一个 id 可能同时躺在多个属性里，先取说得最清楚的那个）
    items.sort(key=lambda kv: 0 if kv[0] in _MATERIAL_KINDS else 1)
    for attr, value in items:
        for item in (value if isinstance(value, (list, tuple)) else [value]):
            if item is None:
                continue
            if _value_holds_ref(item, ref):
                return _MATERIAL_KINDS.get(attr, f"{attr} 素材")
    return ""


def assert_no_dangling(draft) -> "list[str]":
    """§0.4：入轨后才挂的素材不会被注册，只在 extra_material_refs 里留下悬空引用。

    ⚠️ **必须用 `getattr(..., None) or []` 取值**：`EffectSegment`（独立特效轨道，
    SKILL.md §1.6 模式 B 教的写法）**没有** `extra_material_refs` 属性，直接访问会
    AttributeError → 检查崩掉 → 整轮判定变成 runner-error rc=2，**而且后面的检查全部不跑**
    （2026-10-14 实测复现：`AttributeError: 'EffectSegment' object has no attribute
    'extra_material_refs'`，草稿本身其实已正确保存 = 假失败）。
    """
    known = set()
    for value in vars(draft.materials).values():
        if not isinstance(value, list):
            continue
        for item in value:
            if isinstance(item, dict):
                known.update(v for v in item.values() if isinstance(v, str))
            else:
                known.update(v for v in vars(item).values() if isinstance(v, str))
    tracks = draft.tracks or {}
    items = tracks.values() if hasattr(tracks, "values") else (tracks or [])
    bad = []
    for tr in items:
        for idx, seg in enumerate(getattr(tr, "segments", None) or []):
            for ref in (getattr(seg, "extra_material_refs", None) or []):
                if ref not in known:
                    name = getattr(tr, "name", "?")
                    bad.append((name, idx, ref, _segment_kind(seg), _ref_owner(seg, ref)))
    if not bad:
        return []
    # ⛔ 这里必须**自带诊断**：2026-10-15 真机实测，只回一行 `dangling_refs=[…]` 时，
    #    模型为了定位它，白烧了 **7 次工具调用**（读检查源码 → 翻草稿 JSON → 猜素材类型 →
    #    读库源码 add_transition）。原因几乎总是"片段级素材挂晚了"，所以直接把答案写在这里。
    # ⭐ 2026-10-23（§23.105 A2）：再补一层 —— **每条 id 标出归属**。真机取证显示模型看到
    #    `dangling_refs=[…]` + 同一轮的 `fixed-dangling-speed（不用改）` warn 时，会以为这批
    #    是"已自动补登记的变速素材"⇒ 去改错地方。带上归属（转场/滤镜/动画…）后一眼可分。
    #    ⚠️ 仍然**一个字都不放宽判定**：条目、rc、FAIL 与否全与修前一致，只多写「是谁」。
    where = "；".join(
        f"轨道「{t}」第 {i + 1} 个片段（{kind}）引用了 `{r[:8]}…`"
        f" ⇒ 归属={owner or '未识别（不是变速素材：变速那条已被执行器自动补登记）'}"
        for t, i, r, kind, owner in bad[:4]
    )
    owners = sorted({f"{kind}·{owner or '未识别'}" for _, _, _, kind, owner in bad})
    return [
        f"dangling_refs={[r for _, _, r, _, _ in bad]}（{where}）",
        f"归属合计（{len(bad)} 条）：{'；'.join(owners)}",
        "最可能的原因：片段级素材（add_transition / add_effect / add_filter / add_animation）"
        "在 add_segment() **之后**才挂 —— 库不会把它登记进 draft.materials，只在 extra_material_refs "
        "里留下悬空引用（SKILL.md §0.4）。",
        "修法：先建 segment → 把素材挂到**这个** segment 上 → **最后**才 add_segment。"
        "例：`seg_a.add_transition(TransitionType.from_name(\"叠化\"), duration=\"0.5s\")` "
        "必须写在 `draft.add_segment(seg_a, \"主轨道\")` **之前**。",
        # ⭐ §23.105 A1 的另一半：从 FAIL 这一侧也把「两批引用不是一回事」说清楚。
        "⚠️ 本行与 `fixed-dangling-speed` 那条 warn **不是同一批引用**：那条只针对「变速(speed)」素材"
        "（已由执行器自动补登记）⇒ 它说的「不需要改脚本」**不覆盖**这里列出的 id，本行必须照上面修法改。",
    ]


# ⛔ 【不要改成"枚举属性名"的写法】
#
# 曾有人试图把它"优化"成硬编码名单：
#     for name in ["videos", "audios", "filters", "effects", "speeds", ...]:
#         for item in (getattr(draft.materials, name, None) or []): ...
#
# 这会引入两个真实错误：
#   ① 名单里的 `effects` / `sound_channel_mappings` / `beats` 在库中**根本不存在**
#      → getattr 静默给 None → 少收集一批已知字符串
#   ② 漏掉真实存在的 `video_effects` / `chromas` / `mix_modes`
#      → 实测复现**假阳性**：草稿加一个画面特效后，合法引用被报成"悬空"
#      → 正常草稿被判 fail，直接违反"历史模板零失效"
#
# `vars(draft.materials).values()` 是自省写法：不枚举名字，所以不会漏、也不会写错名。
# 实测：含 [片段 + 滤镜 + 变速 + 画面特效] 的草稿上收集到 12 个已知字符串，悬空判定 0 假阳性。


def assert_no_empty_segments(draft) -> "list[str]":
    """§1/§22：时长漏写单位或写 `"auto"` → `tim()` 返回 0 → 零长度片段 → 画面消失。

    取值同样防御式：任何一类片段缺 `segments`/`target_timerange` 都不该让检查崩掉。
    """
    bad = []
    # ⛔ 2026-10-19（外部评审第 3 条，实测确认）：这里原来写死 `(draft.tracks or {}).items()`，
    #    `tracks` 若是 list 就直接 AttributeError ⇒ **整条检查崩掉**。同族的 `_iter_tracks`（JSON 级）
    #    早就做了双形态防御，对象级这条路却漏了 —— 补齐，别让一个形态差异把检查变成"看不见"。
    _tracks = getattr(draft, "tracks", None) or {}
    _pairs = _tracks.items() if hasattr(_tracks, "items") else enumerate(_tracks)
    for name, tr in _pairs:
        for i, seg in enumerate(getattr(tr, "segments", None) or []):
            tgt = getattr(seg, "target_timerange", None)
            src = getattr(seg, "source_timerange", None)
            if tgt is not None and getattr(tgt, "duration", 0) <= 0:
                bad.append((name, i, "target", tgt.duration))
            if src is not None and getattr(src, "duration", 0) <= 0:
                bad.append((name, i, "source", src.duration))
    if not bad:
        return []
    # 报错即指令（2026-11-13 真机：同一条 FAIL 连发两轮，模型改 4 次才修对 —— 只给元组
    # 等于让它猜；这里把两类成因分别写清楚，JSON 兜底路径下面有同款）。
    return [f"empty_segments={bad}",
            "最可能的原因：target ≤ 0 ⇒ 时长漏写单位（\"2\" 而非 \"2s\"）或写了 \"auto\"，"
            "库的 tim() 静默返回 0；source ≤ 0（负数）⇒ 源区间 `src_out < src_in` 或"
            " `src_in + 片段时长` 算成了减。修法：duration 用带单位的正时长，"
            "并保证 `src_out > src_in`。"]


def assert_binding(draft, expect: dict) -> "list[str]":
    """§8.4 binding 约束 —— **新增能力**，此前无任何校验。

    `expect = {"width": 1920, "height": 1080}`；画幅取素材原生比例（§6.4 #2）。

    ⚠️ **实测过的坑**：片段【没有】`.material` 属性 —— VideoSegment / AudioSegment /
    TextSegment 访问 `seg.material` **三类全部抛 AttributeError**，所以
    `getattr(seg, "material", None)` **恒为 None** → 整个校验退化成**永久空操作**
    （永远返回 `[]`、永远不报错）。这恰好是 D8 要消灭的「静默失效」。

    正确取值（均已实测）：
        `seg.material_size`     → VideoSegment = (1920, 1080)；音频/文字**无此属性**
        `seg.material_instance` → Video=VideoMaterial / Audio=AudioMaterial /
                                  **TextSegment 无此属性**（访问即 AttributeError，不是 None）

    ⚠️ 本函数是**对象级**实现（拿得到 draft 对象时用）；执行器实际走 `json_binding`
    —— 它只拿得到落盘 JSON，判据一致但数据来源不同。
    """
    out = []
    for tr in (draft.tracks or {}).values():
        for seg in (tr.segments or []):
            size = getattr(seg, "material_size", None)      # 首选：直给 (w, h)
            if size is not None:
                w, h = size
            else:
                mat = getattr(seg, "material_instance", None)   # 兜底
                if mat is None:
                    continue                                    # 文字等无宽高者跳过
                w, h = getattr(mat, "width", None), getattr(mat, "height", None)
            # 修 2026-10-15 外部清单指出的两处：① 只比 width 不比 height；
            # ② expect 缺 height 时 expect["height"] 直接 KeyError ⇒ 用 .get 并且两边都比。
            ew, eh = expect.get("width"), expect.get("height")
            bad_w = ew is not None and w not in (None, ew)
            bad_h = eh is not None and h not in (None, eh)
            if bad_w or bad_h:
                out.append(f"aspect_mismatch seg={type(seg).__name__} mat={w}x{h} "
                           f"expect={ew}x{eh}")
    return out


# ── B 方案兜底：钩子没捕获到草稿时，直接复核落盘 JSON ────────────────────────
#
# 触发条件：库改了内部 API，或模型脚本绕开 `DraftFolder.create_draft`
# （例如直接用 `ScriptFile`）。这两条路都不会经过猴子补丁，所以必须能事后校验，
# 否则「没捕获到」就会退化成「当作没问题」。

def json_known_ids(content: dict) -> set:
    """递归收集 `materials` 里所有字符串值，作为"已知 id"集合。"""
    known = set()

    def walk(node) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, str):
            known.add(node)

    walk((content or {}).get("materials") or {})
    return known


def _iter_tracks(content: dict):
    """遍历落盘 JSON 的 `tracks` —— **它是 list，不是 dict**。

    ⛔ 曾写成 `(content.get("tracks") or {}).items()`：真实草稿里 `tracks` 是 **list**，
    于是 `json_dangling_refs` / `json_empty_segments` **两个函数都崩**
    （`'list' object has no attribute 'items'`），而 `aj_run.py` 的兜底调用点在
    try/except **之外** ⇒ 整条路径**连 `[AJ] result` 都不打印**，模型彻底失去判定
    （2026-10-14 用真实 `draft_content.json` 复现）。这里两种形态都兼容，且永不抛错。
    """
    tracks = (content or {}).get("tracks")
    if isinstance(tracks, dict):
        yield from tracks.items()
    elif isinstance(tracks, list):
        for index, track in enumerate(tracks):
            name = (track or {}).get("name") if isinstance(track, dict) else None
            yield (name or f"#{index}", track)


def json_dangling_refs(content: dict) -> "list[str]":
    known = json_known_ids(content)
    bad = []
    for name, track in _iter_tracks(content):
        for index, segment in enumerate((track or {}).get("segments") or []):
            for ref in (segment or {}).get("extra_material_refs") or []:
                if isinstance(ref, str) and ref not in known:
                    bad.append((name, index, ref))
    return [f"dangling_refs={bad}"] if bad else []


def json_empty_segments(content: dict) -> "list[str]":
    """§1/§22：JSON 兜底路径的零长度片段检查（与对象级 `assert_no_empty_segments` 对称）。

    ⚠️ 2026-10-16（移植自 v2 迭代轮）：原实现在 `continue` 之后又缩进了一整块判定代码
    ⇒ **永远执行不到** ⇒ 这条检查在 JSON 兜底路径上一直是空操作（「声称查了、实际没查」）。
    字节数零变化的缩进错误，只有用「构造一个零长度草稿看它报不报」才测得出来 ——
    回归 `R_兜底零长度` 用例即为此（手写草稿 JSON 绕过 `create_draft`，走同一条兜底路径）。
    """
    bad = []
    for name, track in _iter_tracks(content):
        for index, segment in enumerate((track or {}).get("segments") or []):
            for field in ("target_timerange", "source_timerange"):
                span = (segment or {}).get(field)
                if not isinstance(span, dict):
                    continue
                # duration=null 是「未知」不是「零」⇒ 跳过该片段，既不误报也不让检查崩
                # （2026-10-15 注释的原意，但缩进错误让它从未生效；这里同时用 isinstance 兜住
                #   字符串型 duration，避免 int("2s") 抛 TypeError 把整个判定再弄丢一次）
                dur = span.get("duration")
                if isinstance(dur, (int, float)) and dur <= 0:
                    bad.append((name, index, field, dur))
    if not bad:
        return []
    # 报错即指令：自带诊断与修法，模型不必再去翻库源码（对照：悬空引用那条实测白烧过 7 次调用）
    return [f"empty_segments={bad}",
            "最可能的原因：时长漏写单位（写成 \"2\" 而不是 \"2s\"）或写了 \"auto\" ——"
            "库的 tim() 会静默返回 0 ⇒ 零长度片段 ⇒ 画面消失且不报错。"
            "修法：duration 用带单位的字符串（例：\"2s\"）或正整数微秒"
            "（SKILL.md 里「时长字符串必须带单位字母」那张表）。"]


def json_local_material_ids(content: dict) -> "list[str]":
    """视频/图片素材的 `local_material_id` 是否为空（**warn 级，不进 problems**）。

    2026-10-19（外部同质产品 jianying-editor-skill 对照所得）：
      · 剪映**自己的引擎确实读这个字段** —— 在 `VECreator.dll`(257MB) / `videoeditor.dll`(67MB)
        / `videoeditor_addon.node` 的字符串表里实测命中 `local_material_id`；
      · 上游 pyJianYingDraft 0.3.0 在 `local_materials.py:123` 给 `VideoMaterial` 写的是 `""`
        （音频是 `self.material_id`，非空）⇒ 真机 39 条草稿量到「视频 170/170 空、音频 26/26 有值」；
      · 同类产品 v1.7.0 的 CHANGELOG 第 5 行记的正是这件事：
        "Fixed JianYing Pro 5.9+ 'media missing' error caused by empty `local_material_id`"。

    ⇒ 本函数是**补丁生效的守卫**：`aj_run._patch_video_material_local_id()` 已在调用方侧补了非空值，
      这里若仍读到空串，说明补丁没生效（「配了但没生效」是本项目招牌失败模式）。
      **只 warn 不 FAIL**：空值 + 素材在草稿目录外才可能触发媒体丢失，而"素材该不该搬进草稿"
      是工程取舍，真机未复现之前判 FAIL 只会白烧一轮（§坑-33 / §坑-40 的教训）。
    """
    materials = (content or {}).get("materials")
    if not isinstance(materials, dict):
        return []
    empty, total = [], 0
    # ⚠️ 图片素材也在 `materials.videos` 里（靠 `type == "photo"` 区分），没有独立的 photos 键。
    for item in materials.get("videos") or []:
        if not isinstance(item, dict):
            continue
        total += 1
        if not str(item.get("local_material_id") or "").strip():
            empty.append(item.get("path") or item.get("id") or "?")
    if not empty:
        return []
    return [
        f"local_material_id_empty={len(empty)}/{total} 个视频/图片素材为空的 local_material_id"
        f"（例：{empty[:3]}）",
        "影响：剪映引擎会读该字段；为空且素材位于**草稿目录之外**时可能报「媒体丢失」。"
        "本 runner 应在调用方侧把 VideoMaterial 补成文件名 stem —— 若这里仍为空，"
        "请查同一次输出的 `local-material-id-patch-skipped=...` 一行（补丁没装上是 runner 的问题，"
        "不是脚本的）。",
    ]


# ── §8.4 画幅绑定（JSON 级）—— 执行器实际使用的那一份 ────────────────────────
# 2026-10-15 外部清单指出：`assert_binding` 是**死代码**（ALL_CHECKS 里没有、aj_run 也不调用）
# ⇒ 画幅绑定校验实际为零。这里补一个**只依赖落盘 JSON** 的实现并接进执行器：
# 判据 = 视频轨各片段的**素材原始宽高**必须等于素材事实里的画布（AJ_FACTS.canvas）。
# 素材没有宽高（音频/文字/图片）就跳过；事实里没有画布就整体跳过（宁可漏报不误报）。
def json_binding(content: dict, expect: "dict | None") -> "list[str]":
    """画幅绑定：**草稿画布**必须与素材事实的画幅一致（§8.4）。

    ⛔ 判据**不**拿"每个视频素材的原始宽高"逐个比 —— 图片素材与画布比例不同是正常的
    （1080x1350 的照片放 1920x1080 画布、靠缩放放置），那样会误报。
    判据与 `scripts/accept-draft.py` 一致：读 `draft["canvas_config"]`
    （真实草稿实测形如 `{"width": 1920, "height": 1080, "ratio": "original"}`）。
    比较用**宽高比 + 容差**：素材里 1920x1080 与 2044x1080 混用时（回归夹具就是这种）
    按像素死比会误报，按比例比才稳。容差 2%。
    """
    if not expect:
        return []
    ew, eh = expect.get("width"), expect.get("height")
    if not ew or not eh:
        return []
    canvas = content.get("canvas_config") or {}
    w, h = canvas.get("width"), canvas.get("height")
    if not w or not h:
        # ⛔ 没有 canvas_config 的草稿是**合法存在**的（回归夹具里就有）⇒ 读不到就**跳过**，
        #    不能报 FAIL —— 判据不得比现实更严（2026-10-15：第一版报 canvas_missing，
        #    当场把 B_JSON兜底 那条既有用例判成失败，说明判据定错了）。
        return []
    if abs((w / h) - (ew / eh)) <= 0.02:
        return []
    return [f"canvas_mismatch draft={w}x{h}({w / h:.3f}) expect={ew}x{eh}({ew / eh:.3f})"
            f"（修法：create_draft 的画幅要跟素材一致，竖素材别用 1920x1080 画布）"]


# ── §8.4 画幅绑定（JSON 级）② 跨族混用：**竖素材别配横画布**（2026-10-22，档案 §23.100）──
# 真机缺陷（T2 那次）：素材夹里有竖的（`still.png` 1080x1920、`vertical.mp4` 1080x1920），
# 成片却是 **1920x1080**，竖素材被缩放进横画布 ⇒ **左右黑边**；模型自己都在收尾时问
# 「要不要改成 1080x1920 重出一版」—— 这本该是 binding 直接拦下的**缺陷**，不是风格差异。
#
# 为什么既有的两条画幅判据都没拦住（逐条实测过，不是猜）：
#   ① `json_binding` / `_canvas_verdict` 的**硬**档要求事实里有**显式**画布键
#      （canvas/canvas_size/resolution/video_canvas），而探针**从不写**这些键（aj_run.py 的注释
#      自己写着「探针目前不写这些键」）⇒ 硬档在生产里**恒不触发**（又是一条死代码）；
#   ② 软档（`canvas_unmatched`）只在「草稿比例跟**任何**素材都对不上」时才说话 ——
#      本次草稿比例 = 1920x1080 = 素材夹里的**多数族** ⇒ **一个字都不说**。
#   ⇒ 「画布=多数族」正是这次事故的形态，所以判据不能建立在"多数族"上（那也正好撞上坑-40：
#      从现实**推断**出来的期望值不许当硬判据 —— §23.42 真机上把合法的竖屏草稿判成 FAIL 过）。
#
# ⇒ 本条的判据只用**两个已落盘的事实**，不做任何推断：
#   · 画布：`canvas_config.width/height`（草稿自己写的）；
#   · 时间线里**实际用到**的素材：`materials.videos[]` 的 `width/height`
#     （库只在 `add_segment()` 时登记素材 ⇒ 这里就是**真的进了成片**的那些，§0.4 已实测）。
#   条件 = 某个入轨素材是**竖**的（height > width）而画布是**横**的（width > height），
#   且两者比例差 > `ASPECT_FAMILY_TOL`（10%：实测 `2044x1080` 与 16:9 只差 6.5% 属同族）
#   ⇒ 该素材必然被缩放进横画布留黑边 ⇒ 违反 §8.4 + 注入的 `AGENTS.md` 明文规则
#   「⛔ 非标准 16:9：… —— 竖素材别配横画布」。
# ⭐ 2026-11-20 用户裁决：这条**只发提示、不判失败** —— 跨族可以是画中画/留边的创作选择，
#    而且判据只看素材与画布，看不到 CropSettings（裁切后铺满也会被报）⇒ 不配拥有否决权。
#
# ⛔ **反向不新增判据**（横素材配竖画布 ⇒ 沿用既有两档语义：能对上某个素材就一个字不说）：
#    2026-10-16 真机验收过「用户**明确要竖屏**、素材以横版为主」是**合法**交付（§23.42），
#    回归用例 L/O 就是那件事的判别器 ⇒ 不许顺手收紧它们（判据不得比现实更严）。
#    有意的跨族（画中画 / 留边）走脚本级豁免 `allow_aspect_mix = True`（与其它豁免同一条链路）。
#
# ⭐ 画幅**族**容差：**全项目只此一处定义**（§5 分级器的「素材一致性」也复用它 ⇒ 一个语义一个数）。
#    0.10 的实测依据：`2044x1080` 与 16:9 只差 **6.5%**（同一族），竖素材 `1080x1920` 差 **68%**
#    （不同族）⇒ 阈值落在这条**实测空隙** (6.5%, 68%) 里，取整数 10%。
#    （画幅 binding 的 `canvas_mismatch` 那条仍用 **2%** —— 那条比的是"画布 vs 权威画布"，
#      口径本就该严；这里比的是"族"，⛔ 两个容差不许混用。）
ASPECT_FAMILY_TOL = 0.10
ASPECT_CLASH_TOL = ASPECT_FAMILY_TOL   # 本条判据用的族容差（与分级器同值，见上）


def json_aspect_clash(content: dict, allow: bool = False) -> "list[str]":
    """⛔ 竖素材入轨 + 横画布 ⇒ 必然留黑边（只有落盘草稿，零推断）。见本节注释。"""
    if allow:
        return []
    canvas = content.get("canvas_config") or {}
    cw, ch = canvas.get("width"), canvas.get("height")
    if not cw or not ch or cw <= ch:
        return []                       # 画布不是横画布（竖/方画布）⇒ 不属于本条
    out = []
    for item in ((content.get("materials") or {}).get("videos") or []):
        if not isinstance(item, dict):
            continue
        w, h = item.get("width"), item.get("height")
        if not w or not h or w >= h:
            continue                    # 不是竖素材（横/方）
        if abs((w / h) - (cw / ch)) <= ASPECT_CLASH_TOL:
            continue                    # 同族（例如 1080x1920 与 9:16 的画布）⇒ 不算跨族
        name = Path(str(item.get("path") or item.get("id") or "?")).name
        out.append(
            f"aspect_clash 竖素材 {name}（{w}x{h}）进了横画布 {cw}x{ch}（{cw / ch:.3f}）"
            f"⇒ 它会被缩放进画布、左右留黑边。若这不是有意跨族：① 画布改成竖的 —— "
            f"create_draft(name, 1080, 1920) 并把横素材按同族处理；"
            f"② 只用同族素材进时间线（把这个竖素材去掉，或先 CropSettings 裁成同族再入轨）；"
            f"有意跨族（画中画 / 留边）就忽略这条提示（⛔ 它不判失败；不想再看到可写 allow_aspect_mix = True）")
    return out


# ── §8.2/§8.4 binding ② 输出时长 · ③ 音频与视频的长度关系（2026-10-22 新增）────
# 设计文档 §8.2 把这两条列进 binding 清单（「约束项被违反 = bug，不是风格差异」），
# §8.4 要求把它们 assert 化（「落在 ① 代码层，零 token 成本，且必然生效」）。
# ⭐ 2026-11-20 用户裁决后两档**全部只提示**（`aj_run.py` 侧走 advisory，不进 problems）：
#   · ② 输出时长 = 用户明说**要求**的读数 ⇒ 发出来给模型核对，不否决成片；
#   · ③ 音画等长 = 工程口径，音乐自然结束 / 有意静音收尾都是创作 ⇒ 同样只提示。
# 两条都带**脚本级显式豁免**开关（`allow_duration_miss = True` / `allow_av_gap = True`），
# 与 `allow_tail_gap` / `allow_beat_sync` / `allow_pacing` 同一条回收链路。
# ⛔ 只在「用户**明确**说了」时才判：用户没提时长 ⇒ `expect` 为空 ⇒ 整条不判
#    （判据不得比现实更严 —— 与 `json_binding` 那句「读不到就跳过」同一纪律）。
#
# 容差 0.5s 的**实测依据**（2026-10-22，本机真实草稿逐字节读 `draft_content.json`）：
#   · 合法实现是**精确命中**：`五秒鼓点卡点_v2/_v3/_v5`（用户要 5s）⇒ 成片 5.000s，误差 **0.000s**；
#     `十五秒慢节奏Vlog`（15s）⇒ 15.000s，误差 **0.000s** ⇒ 能对上目标时长的 4 个真实草稿**全是 0.000s**；
#   · 音频轨与画面轨的关系在这 4 个草稿里同样是 **0.000s**（音乐轨起止与画面完全对齐）；
#   · 已知真缺陷偏 **1.5s**（脚本自称十秒卡点、成片 8.50s ⇒ 片尾 1.5s 黑帧，档案有记）。
#   ⇒ 阈值取 0.5s：远大于实测合法值（0.000s），又只有实测缺陷值的 1/3（真缺陷照样拦得住）。
#   0.5s 与既有 `TAIL_GAP_TOLERANCE_US` 同量纲同理由（转场/取整的正常误差）。
OUTPUT_DURATION_TOL_US = 500_000
AV_DURATION_TOL_US = 500_000

def json_output_duration(content: dict, expect_s, allow: bool = False) -> "list[str]":
    """成片总时长对不对得上**用户明说的时长**（§8.2 binding ② / §8.4）。

    `expect_s` 由调用方从脚本声明的 `AJ_REQUEST`（用户原话）里解析 —— 见 `parse_target_seconds`。
    用户没说 / 说法有歧义（出现两个不同数值）⇒ 调用方传 `None` ⇒ **不判**。
    """
    if allow or not expect_s:
        return []
    try:
        want_us = int(round(float(expect_s) * 1_000_000))
    except (TypeError, ValueError):
        return []
    got_us = int(content.get("duration") or 0)
    if got_us <= 0:
        return []                        # 读不到成片长度 ⇒ 不误报（落盘那条检查会说清）
    diff_us = abs(got_us - want_us)
    if diff_us <= OUTPUT_DURATION_TOL_US:
        return []
    return [f"output_duration_miss=成片 {got_us / 1e6:.2f}s，用户明说的是 {want_us / 1e6:.2f}s"
            f"（差 {diff_us / 1e6:.2f}s，容差 {OUTPUT_DURATION_TOL_US / 1e6:.1f}s）"
            f"—— 用户按这个时长发布/投放时，贴近它更稳妥。"
            f"修法：用段落时长与段数凑到目标（素材总时长见 `AJ_FACTS[\"total_seconds\"]`）；"
            f"确实有意不做成这个时长（例如跟着音乐自然结束）就忽略这条提示（⛔ 它不判失败；"
            f"不想再看到可写 allow_duration_miss = True）"]


def json_av_duration(content: dict, allow: bool = False) -> "list[str]":
    """音频轨与视频轨的**长度关系**（§8.2 binding ③ / §8.4）。

    ⛔ **只报 `json_tail_gap` 看不到的那一个方向**：从 0 起的音频轨比画面**短** ⇒ 尾部静音
       （音乐/口播提前结束，用户听到的是「音乐断了」）。
       反方向（音频比画面长）会让成片长度由音频决定 ⇒ `json_tail_gap` 已经会报「片尾黑帧」
       ⇒ 这里一个字都不说（同一件事不报两遍，与 §23.97 音频侧/视觉侧锚点的让位规则同一纪律）。
    ⛔ 起点不≈0 的音频轨（插曲/音效）**不判** —— 它本来就只覆盖一段，不是「全长音乐」。
    ⛔ 完全没有音频轨**不判**（纯画面草稿合法；本机真实草稿里就有）。
    """
    if allow:
        return []
    video_end = 0
    audio_tracks: "list[tuple[int, int]]" = []
    for _name, track in _iter_tracks(content):
        kind = (track or {}).get("type")
        starts, ends = [], []
        for segment in (track or {}).get("segments") or []:
            span = (segment or {}).get("target_timerange") or {}
            if not isinstance(span, dict):
                continue
            start = int(span.get("start", 0) or 0)
            starts.append(start)
            ends.append(start + int(span.get("duration", 0) or 0))
        if not ends:
            continue
        if kind == "video":
            video_end = max(video_end, max(ends))
        elif kind == "audio":
            audio_tracks.append((min(starts), max(ends)))
    if video_end <= 0 or not audio_tracks:
        return []
    out = []
    for start, end in audio_tracks:
        if start > AV_DURATION_TOL_US:
            continue                     # 不是「从 0 起的全长音乐」⇒ 不判
        if end >= video_end - AV_DURATION_TOL_US:
            continue
        out.append(f"av_duration_gap=从 {start / 1e6:.2f}s 起的音频轨只到 {end / 1e6:.2f}s，"
                   f"画面到 {video_end / 1e6:.2f}s ⇒ 尾部 {(video_end - end) / 1e6:.2f}s 没有声音"
                   f"（成片变成「音乐断了」的静音收尾）。音频与画面的长度关系是 §8.2 的 binding 约束。"
                   f"若想让音乐盖满全片：把音频裁/铺到画面结尾（或把画面裁到音频结束）；"
                   f"有意静音收尾就忽略这条提示（⛔ 它不判失败；不想再看到可写 allow_av_gap = True）")
    return out


# ── §7.5 节奏-密度映射（2026-10-16 首落地，设计文档 §7.5）─────────────────────
# 设计文档原表：片段平均时长 <1.5s（快切）/ 1.5–3s（中速）/ >3s（慢），
# 对应"可承受的视觉变化密度"高/中/低。这里把它做成**查表**（落点 ① 代码，零常驻 token）。
#
# ⚠️ 阈值**不是拍脑袋**：实测 23 个真实草稿（`D:\JianyingPro Drafts`，排除
#    回归用例）—— 变化点(转场+特效+滤镜)/秒 的分布是 min 0.00 / 中位 0.15 / **max 0.90**；
#    平均镜头 1.00–6.00s；三档都出现过。所以三档上限取「实测最高值再留足余量」：
#    ⚠️ 第一版我把字段名写成 `video_effects`（不存在）⇒ 算出"实测最高 0.90"是**错的**；
#       防误报自证当场抓到误报（`音乐节拍卡点短片` 真实密度 1.53）。真名是 `effects`。
#    ⚠️ 2026-10-16 真机首验后又上调过快切档：真机一条**合法的**十秒卡点短片跑到 1.90/秒
#       （10 段 1s + 转场9 + 特效10），离原上限 2.1 只剩 10% 余量 ⇒ 再密一点就误报。
#       快切档按设计原表本来就"允许密"，所以它的上限只当**荒唐值**护栏，不当审美约束。
# ══════════════════════════════════════════════════════════════════════════════
# ── §7.4 锚点原则（2026-10-16）：全片要有记忆点、不允许全程同一强度（数量不设上限）──
#   数据来源：① 高潮时刻 = 音频 RMS 包络峰值（`beats.climax_s`，探针零额外解码算出）
#            ② **视觉**锚点 = V1 的 `visual.highlights`（画面运动高光窗口，2026-10-22 接入 §23.97）
#            ③ 段级"强处理" = 片段 extra_material_refs 里是否挂了 特效/动画/转场
#               ⚠️ 实测（§23.49）：**滤镜**落在 `materials.effects`，与特效同键，所以这里
#                 只认 `video_effects`（画面/人物特效）+ `material_animations` + `transitions`
#                 —— 滤镜算"调色"，不算"强度"，否则每个套了统一滤镜的片子都会被误报。
CLIMAX_SUSTAIN_MIN = 0.25   # p90/peak：低于此值说明大部分是静音（打点测试音 0.04）⇒ 不给建议
CLIMAX_RATIO_MIN = 1.15     # peak/p90：低于此值说明曲子平铺直叙（实测平轨 1.01）⇒ 没有高潮
#    ⭐ §23.107（2026-10-23 真机 13 分钟那次）：「谁才算全片的**音乐基准**」——
#    只有**覆盖成片大部分时长**的那一段音频才算（BGM，或实拍原声全片铺底）。
#    1 秒一剪的画面素材、零散音效**永远不是**音乐基准（它们的音频只是素材自带的杂音）。
CLIMAX_COVER_MIN = 0.6      # 该段落 target 时长 ≥ 成片总时长 × 此值 ⇒ 才算声音基准


def _ids_of(content: dict, keys) -> set:
    mats = (content or {}).get("materials") or {}
    return {m["id"] for k in keys for m in (mats.get(k) or []) if m.get("id")}


# 硬处理 = 画面/人物特效 + 动画（真正"加料"）。⚠️ **转场不算硬处理**：
#   真机实测（2026-10-16）「十五秒慢节奏Vlog」每段之间都是叠化，第 2 段**只有**转场，
#   若把转场当硬处理 ⇒ 会误判成"全程同一强度"（其实是克制）。所以：
#   · 「全程同一强度」分支只认硬处理；· 「最响处有没有处理」分支把转场也算（更保守、更少误报）。
_CLIMAX_ANY = ("video_effects", "material_animations", "transitions")


def _sharp_animations() -> set:
    """「锐动画」= 族表里 高能冲击 / 冷科技 两族的动画名（弹跳/抖动/震动/扫描…）。

    ⚠️ 为什么不能把 `material_animations` 一律算强（真机 2026-10-16 实测误报）：
       「15秒慢节奏Vlog」4 段全都挂了 `渐显/渐隐` —— 那是**慢档本来就该做**的轻微动画
       （§7.5 的慢档指引自己就写着「动画轻微放大/渐显」）⇒ 判成"全程同一强度"会让模型
       把动画删掉，**越改越差**。所以：温和动画不算强，只有锐族动画算强。
    """
    out = set()
    for fam in ("高能冲击", "冷科技"):
        out |= set((TONE_FAMILIES.get(fam) or {}).get("animation") or [])
    return out


def _strength_ids(content: dict) -> "tuple[set, set]":
    """`(硬处理 id 集, 任何处理 id 集)` —— §7.4 的音频侧段级判据与视觉侧锚点判据**共用同一套口径**
    （⛔ 不造第二套：转场算"任何处理"但不算"硬处理"，见上方 `_CLIMAX_ANY` 的实测注释）。"""
    hard = _ids_of(content, ("video_effects",))
    sharp = _sharp_animations()
    for m in ((content or {}).get("materials") or {}).get("material_animations") or []:
        names = [a.get("name") for a in (m.get("animations") or [])]
        if any(n in sharp for n in names):
            hard.add(m["id"])
    return hard, _ids_of(content, _CLIMAX_ANY)


def json_strong_segments(content: dict) -> list:
    """画面段级强度：[(start_us, end_us, 有强处理, 有任何处理)]（视频轨，按时间排序）。"""
    hard, any_ = _strength_ids(content)
    out = []
    for track in (content or {}).get("tracks") or []:
        if track.get("type") != "video":
            continue
        for seg in track.get("segments") or []:
            tr = seg.get("target_timerange") or {}
            start, dur = int(tr.get("start") or 0), int(tr.get("duration") or 0)
            refs = set(seg.get("extra_material_refs") or [])
            out.append((start, start + dur, bool(refs & hard), bool(refs & any_)))
    return sorted(out)


def _material_path_by_id(content: dict) -> dict:
    """素材 id → 归一化路径（视频/图片/**音频**都算 —— §23.107 起音频侧要认音频轨）。"""
    out = {}
    mats = (content or {}).get("materials") or {}
    for key in ("videos", "images", "audios"):
        for m in mats.get(key) or []:
            if m.get("id") and m.get("path"):
                out[m["id"]] = _path_key(m["path"])
    return out


def _timeline_span(content: dict) -> float:
    """成片总时长（秒）= 视频轨所有段落的最远结束点（§7.4 判"这段音频铺了多满"的分母）。"""
    end = 0
    for track in (content or {}).get("tracks") or []:
        if track.get("type") != "video":
            continue
        for seg in track.get("segments") or []:
            tr = seg.get("target_timerange") or {}
            end = max(end, int(tr.get("start") or 0) + int(tr.get("duration") or 0))
    return end / 1e6


def _climax_candidates(content: dict, facts_materials) -> list:
    """§7.4 音频侧候选：`[(成片时刻, 素材名, 素材内时刻, ratio), …]`。

    ⭐ §23.107 真机教训（2026-10-23，13.5 分钟那次 `快闪卡点混剪_v18`）——旧实现有两个 bug：
      ① **主体错**：它拿 `json_used_materials` 里**第一个**够起伏的素材当"音乐"，于是把
         `s1.mp4`（一段**画面素材自带的杂音**，素材内 0.4s、ratio 1.51）当成了全片音乐；
      ② **时间基准错**：它把**素材内时刻直接当成成片时刻** ✗ ⇒ 于是去要求"成片 0.0~1.0s 那段
         上特效"，而 `s1.mp4` 实际落在成片 7.0~8.0s（那里**有**处理）⇒ **误报**，
         模型解释对了（"这个提示指向的是它的素材内部时间"）却仍被逼着改了 3 轮 ✗。
    ⇒ 两条纪律（与视觉侧 `json_visual_anchors` 同构，⛔ 不造第二套）：
      ① **主体**：只认 target 时长 ≥ 成片总时长 × `CLIMAX_COVER_MIN` 的那一段（BGM / 实拍原声）；
         1 秒一剪的画面素材、零散音效**永远不是**音乐基准；
      ② **时间**：素材内时刻必须经 `source_timerange` 映射成成片时刻；高潮被剪掉（不在
         source 范围内）或该段被变速/拉伸过 ⇒ **不是锚点**（范围纪律，同视觉侧）。
    """
    span = _timeline_span(content)
    if span <= 0:
        return []
    by_key, by_name = {}, {}
    for m in (facts_materials or []):
        by_key[_path_key((m or {}).get("path"))] = m
        n = str((m or {}).get("name") or "").lower()
        if n:
            by_name.setdefault(n, m)
    paths = _material_path_by_id(content)
    out = []
    for track in (content or {}).get("tracks") or []:
        for seg in track.get("segments") or []:
            mid = seg.get("material_id")
            if not mid:
                continue
            k = paths.get(mid)
            if not k:
                continue
            f = by_key.get(k) or by_name.get(k.rsplit("/", 1)[-1])
            if not f:
                continue
            b = f.get("beats") or {}
            cs = b.get("climax_s")
            if cs is None or (b.get("climax_sustain") or 0) < CLIMAX_SUSTAIN_MIN:
                continue
            if (b.get("climax_ratio") or 0) < CLIMAX_RATIO_MIN:
                continue
            tr = seg.get("target_timerange") or {}
            sr = seg.get("source_timerange") or {}
            t0, td = int(tr.get("start") or 0), int(tr.get("duration") or 0)
            s0, sd = int(sr.get("start") or 0), int(sr.get("duration") or 0)
            if td <= 0 or sd <= 0:
                continue
            if td < CLIMAX_COVER_MIN * span * 1e6:      # ① 主体：没铺满 ⇒ 不是全片音乐基准
                continue
            if abs(sd - td) > 0.02 * 1e6:               # 变速/拉伸过的段不是"原声铺底"
                continue
            cs_us = cs * 1e6
            if not (s0 <= cs_us < s0 + sd):             # ② 高潮被剪掉了 ⇒ 不是锚点
                continue
            out.append(((t0 + (cs_us - s0)) / 1e6, f.get("name") or "音频", float(cs),
                        float(b["climax_ratio"])))
    return out


# ⭐ §23.111：两条分支①（"该给记忆点的地方还没给"）共用的**收敛提示**。
#   真机实测（§23.110，同一次任务）：好容易把特效收到只剩主次几处，**紧接着的后续编辑又把它带回
#   全片强特效** ⇒ 又触发"处处都强"那条 ⇒ 在 2 处 ↔ 56 处之间来回摆 ✗。
#   根因：分支① 只说"把最强的处理放在这里"，**没说"到此为止、别再扩散"** ⇒ 模型按建议加一处、
#   顺手把别处也加上。⇒ 在建议尾部直接写清收敛边界（⛔ 纯措辞：判定、阈值、分支互斥一个字没动）。
CONVERGENCE_HINT = (
    "；⛔ 只加这一处就够 —— 一旦记忆点已达标，⛔ **别在后续编辑里把它带回全片强特效**（那等于没有主次）；"
    "这条只是建议，⛔ 不值得为它反复重跑"
)


def json_climax_advice(content: dict, facts_materials=None) -> list:
    """§7.4：只 warn。没数据 / 打点音 / 平曲 / 时间对不上 ⇒ **一律不出声**（零误报优先）。

    ⚠️ 两个分支**互斥**（§23.107）：①「处处都强」一旦成立，② 的"这里没处理"就是自相矛盾的
    —— 真机实测（同一次任务）模型先按 ① 把特效删到只剩 2 处（正是 §7.4 要的"有主次"），
    紧接着 ② 又骂它"最响处没处理"⇒ 在 2 处 ↔ 19 处之间来回摆 ⇒ 白烧 3 轮。
    所以：② **只在全片一个记忆点都没有（强处理数 = 0）时**才说；已有强处理就是 §7.4 要的效果。
    """
    segs = json_strong_segments(content)
    if len(segs) < 2:
        return []
    out = []
    if len(segs) >= 3 and all(s[2] for s in segs):
        out.append(f"{len(segs)} 段画面**全都**上了强特效/弹跳类动画 ⇒ 全程同一强度、没有记忆点（§7.4）⇒ "
                   f"建议留出主次：强处理集中在少数几处，其余段落克制下来，高潮才显得出来"
                   f"（温和动画如渐显/渐隐、以及转场叠化都**不算**强处理）")
        return out                                  # ⛔ 与分支 ② 互斥，绝不两句一起说
    if any(s[2] for s in segs):
        return out                                  # 已有记忆点（§7.4 要的强处理）⇒ 不再啰嗦
    cands = _climax_candidates(content, facts_materials)
    if not cands:
        return out
    when, name, cs, ratio = max(cands, key=lambda c: c[3])
    host = next((s for s in segs if s[0] <= when * 1e6 < s[1]), None)
    if host and not host[3]:                        # 任何处理都没有（含转场）⇒ 这才是真的没做记忆点
        base = (f"成片 {when:.1f}s" if abs(when - cs) <= 0.05
                else f"素材内 {cs:.1f}s ⇒ 成片 {when:.1f}s")
        out.append(f"音乐「{name}」最响处在 {base}（峰值是常态的 {ratio:.2f} 倍），"
                   f"而那一段（{host[0] / 1e6:.1f}s~{host[1] / 1e6:.1f}s）**没有任何特效/动画/转场** ⇒ "
                   f"§7.4 要求每条片子有记忆点：先判断这里是否就是内容/情绪转折；是的话再把这一次"
                   f"处理放在这里（**内容/节奏强调也算，不一定是特效**），其余段落保持克制；"
                   f"内容高潮在别处就不必为响度加强效，⛔ 更别为了消掉这条建议去加特效"
                   f"{CONVERGENCE_HINT}")
    return out


# ── §7.4 锚点原则 · **视觉侧**（2026-10-22 §23.97）：视觉上最值得处理的那一段有没有被处理 ──
#   当时"未做"的理由是"视觉曲线需更多抽帧"—— 现在 V1 已经产出
#   `materials[i].visual.highlights / motion_curve / cuts_s / step_s`（用户已验收），
#   ⇒ 判据直接用现成数据，**零额外解码**；`_highlight_windows` 的阈值/pad/吸附一个字都没动。
#   ⛔ 只 warn（与音频侧同一条纪律：审美判断 ⇒ 绝不进 problems、绝不影响 rc）。
#   ⚠️ 亮度曲线：`visual.luma_curve` 现在也有（§23.97 顺手导出，零额外解码），但**判据不碰它**
#      —— 亮度型"高光窗口"需要一套设计文档没给、真机也没校准的阈值，造出来就是自创判据。
#      它交给提示面（SKILL §2.13b 的"运动/亮度最强处"）由模型自己看，见 §23.97 的取舍说明。
VISUAL_ANCHOR_HOSTS_MIN = 3     # 「处处都是记忆点」分支的段数门槛（§7.4 讲主次，不设数量上限）


def _video_path_by_id(content: dict) -> dict:
    """素材 id → 归一化路径（`materials.videos[].id` 与段落的 `material_id` 对着）。"""
    out = {}
    for key in ("videos", "images"):
        for m in ((content or {}).get("materials") or {}).get(key) or []:
            if m.get("id") and m.get("path"):
                out[m["id"]] = _path_key(m["path"])
    return out


def json_visual_anchors(content: dict, facts_materials: "list[dict]") -> list:
    """视觉锚点（视频版"最值得处理的那一段"）：每项一个 dict。

    素材时间 → 成片时间的映射（与音频侧"高潮落在使用范围之外就不报"同构的**范围纪律**）：
      · 段落的 `source_timerange` 必须**真的覆盖**高光窗口中心（素材用上了、且高光那段没被剪掉）；
      · 成片时刻 = 段落 `target_timerange.start` + (窗口中心 − source.start) / `speed`；
      · 素材没被用到 / 高光段被剪掉 / 曲线字段缺席（短片与均匀素材都没有 `highlights`）⇒ **不是锚点**。
    ⛔ 这里只做**映射与事实整理**，阈值与窗口边界全部来自 V1（`visual.highlights` 已含 pad 与吸附）。
    """
    by_key, by_name = {}, {}
    for m in (facts_materials or []):
        by_key[_path_key((m or {}).get("path"))] = m
        n = str((m or {}).get("name") or "").lower()
        if n:
            by_name.setdefault(n, m)
    paths = _video_path_by_id(content)
    hard, any_ = _strength_ids(content)
    out = []
    for track in (content or {}).get("tracks") or []:
        if track.get("type") != "video":
            continue
        for seg in track.get("segments") or []:
            path = paths.get(seg.get("material_id"))
            if not path:
                continue
            f = by_key.get(path) or by_name.get(path.rsplit("/", 1)[-1])
            wins = ((f or {}).get("visual") or {}).get("highlights") or []
            if not wins:
                continue
            src = seg.get("source_timerange") or {}
            tgt = seg.get("target_timerange") or {}
            src_start, src_dur = int(src.get("start") or 0), int(src.get("duration") or 0)
            tgt_start, tgt_dur = int(tgt.get("start") or 0), int(tgt.get("duration") or 0)
            speed = float(seg.get("speed") or 1.0) or 1.0
            refs = set(seg.get("extra_material_refs") or [])
            for w in wins:
                try:
                    ws, we = float(w["start"]), float(w["end"])
                except (KeyError, TypeError, ValueError):
                    continue
                center = (ws + we) / 2 * 1e6
                if not (src_start <= center <= src_start + src_dur):     # 高光那段没被用上 ⇒ 不提
                    continue
                at = tgt_start + (center - src_start) / speed
                if not (tgt_start <= at <= tgt_start + tgt_dur):
                    continue
                out.append({"score": float(w.get("score") or 0.0), "peak": float(w.get("peak") or 0.0),
                            "name": (f or {}).get("name") or "素材", "win_s": ws, "win_e": we,
                            "at_us": at, "seg_id": seg.get("id"),
                            "seg_start": tgt_start, "seg_end": tgt_start + tgt_dur,
                            "strong": bool(refs & hard), "any": bool(refs & any_)})
    return sorted(out, key=lambda a: a["at_us"])


def json_visual_anchor_advice(content: dict, facts_materials: "list[dict]") -> list:
    """§7.4 视觉侧：`visual.highlights` 是「画面最该给记忆点的那一段」⇒ 查它有没有被处理。

    两个分支（与音频侧 `json_climax_advice` 同风格：先"该处理的地方没处理"，再"处处都强"）：
      ① **正例**：全片 score 最高的那个高光窗口，落在的那一段**任何特效/动画/转场都没有**
         ⇒ warn（"没有记忆点"）。⚠️ 只认"任何处理都没有"这一支（与音频侧一样保守：把转场
         也算处理 ⇒ 宁可不说，也不误报 —— §23.4x 那次"每段都有叠化其实是克制"的教训）。
      ② **反例**（§7.4 原话「每条视频有 1–2 个高潮处理…不允许全程同一强度」）：≥3 个**不同段**
         各自都承载视觉高光、而它们**全都**上了**强**处理（特效/弹跳类动画）⇒ "处处都是记忆点
         = 没有主次"。⛔ 这里**只认强处理、不认转场/温和动画**（同理：慢档 Vlog 每段叠化 +
         渐显是对的做法）；且当"全片每段都强"已成立时**让位**给音频侧那条（避免同一件事报两遍）。
    """
    anchors = json_visual_anchors(content, facts_materials)
    segs = json_strong_segments(content)
    if not anchors or len(segs) < 2:
        return []
    out = []
    top = max(anchors, key=lambda a: a["score"])
    if not top["any"]:
        out.append(f"画面高光在「{top['name']}」{top['win_s']:.1f}~{top['win_e']:.1f}s"
                   f"（运动峰值 {top['peak']:.1f}，全片最值得给记忆点的一处），"
                   f"它对应成片 {top['at_us'] / 1e6:.1f}s 那一段"
                   f"（{top['seg_start'] / 1e6:.1f}s~{top['seg_end'] / 1e6:.1f}s）"
                   f"**没有任何特效/动画/转场** ⇒ §7.4 要求每条片子有记忆点（强处理别铺满全片）："
                   f"建议先判断这处画面是否值得作为记忆点；若值得，再把这一次处理放在这里"
                   f"（**内容/节奏强调也算，不一定是特效**），其余段落保持克制；"
                   f"内容转折在别处就不必为高光加强效，⛔ 更别为了消掉这条建议去加特效"
                   f"{CONVERGENCE_HINT}")
    hosts = {}
    for a in anchors:
        hosts.setdefault(a["seg_id"], []).append(a)
    if (len(hosts) >= VISUAL_ANCHOR_HOSTS_MIN and all(a["strong"] for a in anchors)
            and not (len(segs) >= 3 and all(s[2] for s in segs))):     # 后者已由音频侧那条报出
        nm = "、".join(f"{hs[0]['name']} {hs[0]['win_s']:.1f}s" for hs in list(hosts.values())[:3])
        out.append(f"画面 {len(hosts)} 处高光（{nm}）**每一处**都上了强特效/弹跳类动画 ⇒ "
                   f"§7.4 要求突出记忆点：处处都给最强处理等于没有主次、观众记不住任何一处 ⇒ "
                   f"建议只留最强的一处（「{top['name']}」{top['win_s']:.1f}~{top['win_e']:.1f}s），"
                   f"其余高光段克制下来（可什么都不加，或只用叠化带过）")
    return out


# ── §7.1② 关系约束（2026-10-16）：由所选族**算出**排除集，判草稿实际用词 ──────
#    ⚠️ 字段路径全部实测（§23.48），三个非显然事实：
#      ① **滤镜**（不管片段绑定还是独立轨道）落在 `materials.effects`，`materials.filters` 是空的；
#      ② **动画名字**藏在 `material_animations[].animations[].name`（两层深）；
#      ③ **字体在草稿里只有 id/path、没有名字** ⇒ 这一层判不了（已知限制，见 §23.48）。
TONE_MATERIAL_SOURCES = {
    "filter": ("effects", None),                        # 滤镜与画面特效**共用** effects 键
    "effect": ("video_effects", None),
    "character_effect": ("video_effects", None),
    "transition": ("transitions", None),
    "animation": ("material_animations", "animations"),  # 名字在 [].animations[].name
}

_TONE_INDEX = None


def _tone_index() -> dict:
    """名字 → 它属于哪些族（跨槽位合并；延迟构建 + 缓存）。"""
    global _TONE_INDEX
    if _TONE_INDEX is None:
        idx: dict = {}
        for fam, slots in TONE_FAMILIES.items():
            for names in slots.values():
                for n in names:
                    idx.setdefault(n, set()).add(fam)
        _TONE_INDEX = idx
    return _TONE_INDEX


def tone_used_names(content: dict) -> set:
    """草稿实际用到的「调性词」名字集合（滤镜/特效/人物特效/转场/动画）。"""
    mats = (content or {}).get("materials") or {}
    out = set()
    for slot, (key, sub) in TONE_MATERIAL_SOURCES.items():
        for m in (mats.get(key) or []):
            if sub is None:
                if m.get("name"):
                    out.add(str(m["name"]))
            else:
                for inner in (m.get(sub) or []):
                    if inner.get("name"):
                        out.add(str(inner["name"]))
    return out


def tone_used_by_slot(content: dict) -> "dict[str, set]":
    """草稿实际用到的调性词**按槽位分组** —— ⭐ 2026-11-05（P1-3）族内空使用判据用
    （跨族冲突只需要「有没有」，空使用要问「哪个槽位一个都没有」⇒ 集合不够 ✓）。"""
    mats = (content or {}).get("materials") or {}
    out: "dict[str, set]" = {slot: set() for slot in TONE_MATERIAL_SOURCES}
    for slot, (key, sub) in TONE_MATERIAL_SOURCES.items():
        for m in (mats.get(key) or []):
            if sub is None:
                if m.get("name"):
                    out[slot].add(str(m["name"]))
            else:
                for inner in (m.get(sub) or []):
                    if inner.get("name"):
                        out[slot].add(str(inner["name"]))
    return out


# ⭐ 2026-11-05（P1-3）：克制族（电影情绪/复古胶片）**滤镜少用合法**（纪实感不能为滤镜破坏）✓
#   ⇒ 空使用只查 transition/animation 两个槽位（方案 §11.4 第 4 条）。
TONE_SPARSE_FILTER_FAMILIES = ("电影情绪", "复古胶片")

# 槽位 → 人话（族内空使用 warn 里给模型看）
TONE_SLOT_LABELS = {"filter": "滤镜", "transition": "转场", "animation": "动画"}


def json_tone_family(content: dict, family: str) -> list:
    """§7.1② 关系约束：只报**跨族**用词，同族混用正常；未声明的族名不报（零误报）。

    ⭐ 2026-11-05（P1-3）加**第二支**：族内空使用反向检查 —— 声明了族、但该族默认动作包的
    槽位（滤镜/转场/动画）零命中 ⇒ 建议按族默认动作包补齐或写明理由 ✓。
    ⛔ 两支**独立**（方案 §11.4）：跨族冲突保持原有文案与优先级，空使用单独一条 ✓；
    ⛔ 克制族滤镜少用合法 ⇒ 只查 transition/animation ✓。
    """
    family = (family or "").strip()
    if not family or family not in TONE_FAMILIES:
        return []
    idx = _tone_index()
    mine = TONE_FAMILIES[family]
    conflicts = []
    for name in sorted(tone_used_names(content)):
        fams = idx.get(name)
        if not fams or family in fams:
            continue                                    # 不认识这个词 / 本来就是本族的 ⇒ 不报
        other = sorted(fams)[0]
        alts = []
        for slot, names in mine.items():
            if slot == "default_baseline":              # ⛔ 动作包槽不是词表 ✗ 跳过（否则 fallback 会把键名当同义词）
                continue
            if name in TONE_FAMILIES.get(other, {}).get(slot, []):
                alts = [n for n in names if n != name][:3]
                break
        if not alts:
            alts = [n for slot, names in mine.items() if slot != "default_baseline"
                    for n in names][:3]
        conflicts.append(f"「{name}」属于{other} ⇒ 建议换成同族的 " + " / ".join(alts))
    out = []
    if conflicts:
        head = f"你声明的调性是「{family}」，但有 {len(conflicts)} 个词属于别的族："
        body = "；".join(conflicts[:4])
        tail = f"（另有 {len(conflicts) - 4} 个）" if len(conflicts) > 4 else ""
        out.append(f"{head}{body}{tail} ⇒ 同一族内混用是正常的，**只有跨族才提醒**；"
                   f"要么换成同族词，要么把 TONE_FAMILY 改成你实际想要的那个族")
    # ⭐ P1-3：族内空使用 —— 槽位按 default_baseline 查（无动作包槽的老词表族 ⇒ 不查 ✓）
    _db = mine.get("default_baseline")
    if isinstance(_db, dict) and _db:
        _slots = ["filter", "transition", "animation"] if family not in TONE_SPARSE_FILTER_FAMILIES \
            else ["transition", "animation"]
        _used = tone_used_by_slot(content)
        _miss = [TONE_SLOT_LABELS[s] for s in _slots
                 if not ((_used.get(s) or set()) & set(mine.get(s) or []))]
        if _miss:
            _pack = "；".join(f"{TONE_SLOT_LABELS[s]}→{_db.get(s)}" for s in _slots)
            out.append(
                f"声明了调性「{family}」，但全片**没用该族的{'/'.join(_miss)}** ⇒ "
                f"先判断本片是否真的需要这族风格：需要就只挑 **1 个统一手法**（参考 {_pack}；"
                f"细则见 references/tone-families.md 默认动作包），内容/时长不需要就保持克制，"
                f"并在收尾说一句理由"
                f"（⛔ 偏离不算做错 ✗ 说一句即可 ✓；⛔ 别为消警告逐项凑）")
    return out


def tone_unknown_family(family: str) -> str:
    """族名写错时给一条自愈提示（列出合法族名，照抄、别加「族」字）。"""
    family = (family or "").strip()
    if not family or family in TONE_FAMILIES:
        return ""
    return (f"脚本里的 TONE_FAMILY = \"{family}\" 不是已知族名 ⇒ 可选："
            + " / ".join(TONE_FAMILIES) + "（**照抄，别加「族」字**）；"
            f"样片画像里的「调性」（如 中性自然/暗调）是**描述词**，⛔ 不能直接当族名；"
            f"拿不准就不写这一行（不写不检查）")


# §7.2 情绪族词表 —— **由枚举自动推导生成**（scripts 见 §23.48；勿手改）
#   生成口径：关键词规则 + 负向词表，全部名字都在 pyJianYingDraft 枚举里真实存在
#   用途：§7.1② 关系约束 —— 由所选族算出「排除集」，判草稿实际用词是否跨族
#   人读版（含选型说明）在 references/tone-families.md
# ══════════════════════════════════════════════════════════════════════════════

TONE_FAMILIES = {
    "冷科技": {
        "filter": ['冷白', '冷蓝', '幽蓝', '流光金属', '清冷', '清冷冬日', '赛博朋克', '金属', '冰雪白', '冷调微曝', '复古蓝调', '暗黑玫瑰', '清冷国风', '清冷情绪感', '清冷暗黑', '清冷破碎III', '蓝调', '蓝调烟火', '蓝调舞曲', '高清冷冬', '黑金', '黑金红'],
        "effect": ['冰霜', '冰霜_II', '动感荧光', '复古蓝调', '强锐化', '扫描光条', '故障', '故障_II', '故障读条', '暗黑剪影', '暗黑噪点', '暗黑蝙蝠', '未来主义', '横纹故障', '横纹故障_II', '毛刺', '电子屏', '精细锐化', '色差故障', '色差故障_II', '荧光扫描', '荧光爱心', '荧光线描', '荧光绿', '荧光蝙蝠', '蓝光扫描', '边缘荧光', '金属背景', '隔行扫描', '霓虹投影', '霓虹摇摆', '霓虹灯', '黑线故障', '像素扫描', '像素故障', '光线扫描', '光谱扫描', '全息扫描', '幻彩故障', '弯曲故障', '故障定格', '故障开幕', '故障震闪', '泛光扫描', '炫光扫描', '爆闪锐化', '电子复古粉', '电音故障', '色散故障', '花屏故障', '花屏故障_II', '荧光星河', '诡异故障', '超强锐化', '轻微故障', '迷幻故障', '霓虹光线', '霓虹闪切'],
        "character_effect": ['扫描_II', '故障描边_I', '未来眼镜', '机械几何', '机械姬_I', '机械姬_II', '电子屏故障', '科技氛围_I', '科技氛围_III', '脸部故障', '赛博朋克_I', '赛博朋克_II', '赛博眼镜', '轻金属', '霓虹特技', '机械环绕_I', '机械环绕_II', '流体故障', '科技氛围_II', '轮廓扫描', '霓虹爱心'],
        "font": ['优设标题黑', '未来黑', 'Aa全息黑体', 'Aa锐智体'],
        "transition": ['冰雪结晶', '圆形扫描', '故障', '故障拼贴', '电视故障_I', '电视故障_II', '信号故障', '信号故障_II', '全息投影', '故障扫描', '故障模糊', '未来光谱', '未来光谱II', '波动故障', '炫光扫描', '色块故障', '色差故障', '荧光爆闪', '蓝光扫描', '赛博马赛克', '透镜故障', '闪屏故障', '霓虹闪光', '霓虹闪光_II'],
        "animation": ['冰雪融化', '扫描', '荧光爆闪', '圆形扫描', '故障打字机', '乱码故障', '冰雪飘动', '故障闪动', '辉光扫描', '故障', '色差故障', '抖动故障'],
        "audio_effect": ['失真电子', '迷幻电子'],
        # ⭐ 2026-11-05（P1-3）：族默认动作包（基线建议 ✓ 非强制；人读版见 tone-families.md）
        "default_baseline": {
            "filter": "冷白/冷蓝/金属系统一滤镜 1 个（⛔ 不叠多个浓滤镜、⛔ 不用暖奶油系滤镜）",
            "transition": "扫描/故障/全息类（科技场景才用，⛔ 不整片套）",
            "animation": "扫描/故障打字机类，节奏利落",
            "intensity": "标准（科技场景可饱满）",
            "pip": "按需（产品演示/数据面板）",
        },
    },
    "温暖治愈": {
        "filter": ['元气新年', '奶油', '奶油肤', '日系奶油', '暖食', '治愈萌宠', '清新', '清新漫和', '元气春颜', '元气焕肤', '元气粉肌', '围炉暖食', '奶油II', '奶油柔肤', '奶油白', '奶油白肤', '奶油美食', '奶油风萌宠', '小清新', '文艺少女', '日漫清新', '日系增色', '日系春和', '春天淡彩', '春日温柔', '晴冬暖阳', '暖阳冬日', '暖食增色', '樱花粉肤', '治愈奶萌', '法式少女', '淡奶油', '清新感', '清新明亮', '清新春日', '清新晴空', '清新暖食', '清新氧晴', '清新绿妍', '清新花妍', '清新质感', '清新透亮', '清新雪肤', '甜心芭比', '轻胶少女', '通透暖食', '阳光肤'],
        "effect": ['加载甜蜜', '复古甜心', '少女心', '少女心事', '少女星闪', '春日樱花', '樱花朵朵', '清新绿格子', '渐显开幕', '温柔细闪', '甜心投影', '白色渐显', '柔和辉光', '樱花飘落', '秋日暖阳'],
        "character_effect": ['日系大头贴', '神明少女', '阳光'],
        "font": ['元气泡泡体', '文轩体', '温柔体', '花语手书'],
        "transition": ['叠化', '叠化扭曲', '心形叠化', '星光叠化', '樱花飞舞'],
        "animation": ['渐显', '果冻_I', '果冻_II'],
        # ⭐ 2026-11-05（P1-3）：族默认动作包（基线建议 ✓ 非强制；人读版见 tone-families.md）
        "default_baseline": {
            "filter": "奶油/清新/暖食系统一滤镜 1 个",
            "transition": "叠化/星光/心形叠化为主（⛔ 不用抖动/爆闪/故障）",
            "animation": "渐显/果冻类轻微动效，不做反复弹跳",
            "intensity": "标准",
            "pip": False,
        },
    },
    "高能冲击": {
        "filter": ['去黄增质', '燃力', '冷调CCD', '发光CCD', '增质CCD', '增质去雾', '清晰增质', '燃空', '电影增质', '聚焦', '高清增质'],
        "effect": ['CCD闪光', 'ins风放大镜', '冲击波', '冲刺', '冲刺_II', '冲刺_III', '动感模糊', '动感色卡', '动感蓝带', '圆形虚线放大镜', '定格闪烁', '抖动', '放大镜', '放映机抖动', '星星闪烁', '星星闪烁_II', '星星闪烁_III', '渐渐放大', '爱心跳动', '爱心跳动_II', '爱心闪烁', '箭头放大镜', '聚焦', '胶片抖动', '色差放大', '负片闪烁', '轻微抖动', '轻微放大', '闪光震动', '闪白', '震动', '动感光束', '动感变焦', '动感扫光', '动感推镜', '动感竖线', '动感运镜', '十字爆闪', '失焦CCD', '彩色火焰', '彩色闪烁', '快闪运镜', '抖动模糊', '拉扯震动', '拟截图放大镜', '放大镜视角', '散光闪烁', '斜线震动', '旋转抖动', '旋转抖动_II', '泛光爆闪', '漏光闪烁', '电光爆闪', '电光爆闪_II', '相机框抖动', '矩形闪白', '纵向跳动', '聚焦色散', '胶片闪切', '脉搏跳动'],
        "character_effect": ['人影爆闪', '动感爱心', '火焰拖尾', '火焰环绕', '火焰翅膀_I', '火焰翅膀_II', '闪烁', '火焰图腾', '闪光放大'],
        "font": ['得意黑', '霸燃手书'],
        "transition": ['动漫火焰', '弹跳', '抖动', '抖动_II', '白光快闪', '闪白', '闪白_II', '震动', '三屏放大', '向下抖动', '图片放大', '微抖动', '手机屏放大', '抖动放大', '抖动缩小', '抖动缩小_II', '摇晃震动', '收缩抖动', '放大左移', '放大镜', '旋转震动', '模糊放大', '横向震动', '涂鸦放大', '滑动放大', '火焰湍流', '燃烧', '燃烧_II', '燃烧_III', '爆闪', '爆闪_II', '爱心冲击', '色散闪烁', '色散闪烁_II', '震动_II', '震动缩小'],
        "animation": ['上下抖动', '动感放大', '动感缩小', '左右抖动', '抖动下降', '放大', '轻微抖动', '轻微抖动_II', '轻微抖动_III', '轻微放大', '交叉震动', '十字震动', '心形放大', '抖动变焦', '抖动横移', '探灯聚焦', '模糊聚焦', '爱心碰撞', '震动波纹', '抖入放大', '放大弹动', '动感摇晃I', '动感摇晃II', '波动放大', '闪光放大', '闪光放大_II', '随机弹跳', '兔子弹跳', '圣诞帽弹跳', '圣诞树弹跳II', '弹入跳动', '慢速放大', '抖动甩入', '放大震动', '星星弹跳', '波浪弹跳', '爱心弹跳', '逐字弹跳', '闪烁集合', '随机弹跳_II', '音符弹跳', '放大_II', '弹出跳动', '收缩震动', '闪烁散开', '爆闪', '跳动', '轻微跳动', '闪烁', '声波震动', '彩色火焰', '放大缩小', '放大镜', '逐字放大'],
        # ⭐ 2026-11-05（P1-3）：族默认动作包（基线建议 ✓ 非强制；人读版见 tone-families.md）
        #   ⛔ 与短视频审美红线对齐（next26/next29）：闪白/震动/爆闪已列违禁 ⇒ 动作包只推放大/弹跳族
        "default_baseline": {
            "filter": "CCD/增质/燃力系统一滤镜 1 个",
            "transition": "放大/弹跳族强调转场（仅限卡点快闪场景，⛔ 不用闪白/震动类违禁转场）",
            "animation": "弹动/放大类强调动画",
            "intensity": "饱满",
            "pip": "允许分屏/放大镜类叠加（卡点场景）",
        },
    },
    "电影情绪": {
        "filter": ['侘寂灰', '情感电影', '情绪电影', '新年电影', '暗调氛围', '深沉', '质感暗调', '质感电影', '青橙', '青橙电影', '高清4K电影', '_4K画质电影', '伤感故事电影', '伤感电影', '假日电影感', '冬绪电影', '冬雪电影感', '凛冬电影感', '初雪电影感', '古罗马电影', '史诗电影', '国风电影', '复古电影感', '大疆电影感', '安塞尔灰调', '富士NC_I', '富士电影', '川秋电影感', '情感故事电影', '新中式电影感', '新年电影感', '春禧电影感', '晴山质感', '暗蓝电影', '暗蓝电影感', '暗调复古电影', '暗调电影', '暗调纪实电影', '浓调电影', '浓郁电影感', '浪漫质感', '深蓝电影感', '清晰电影', '清晰质感', '港风电影', '灰调中性', '灰调日常', '电影光感', '电影叙事感', '电影境遇', '电影增强', '电影大师', '电影往事', '电影感增强', '电影感大片', '电影慢镜', '电影慢镜II', '电影柔光', '电影校正', '电影独白', '高清电影'],
        "effect": ['告白氛围', '暗角', '浪漫氛围', '浪漫氛围_II', '爱心暗角', '电影刮花', '电影感', '电影感画幅', '彩虹光影', '氛围边框', '水光影'],
        "character_effect": ['氛围大头贴', '背景氛围II', '情绪定格'],
        "font": ['今宋体', '宋体', '思源中宋', '思源粗宋', '文艺繁体', '点宋体', '研宋体', '站酷文艺体', '三极黑宋体中粗', '字语咏宋体', '字语康宋体', '字语康宋体繁体'],
        "transition": ['叠化'],
        # ⭐ 2026-11-11：原写 ['情绪加载'] 是**错的** —— 它是 TextLoopAnim（文字循环），
        #   不在 IntroType 里（真机 add_effect / IntroType.from_name 都抛 not found）。
        #   画面动画换成真实存在的 渐显/照片回忆；情绪加载保留给文字层。
        "animation": ['渐显', '照片回忆', '情绪加载'],
        "audio_effect": ['深邃人声'],
        # ⭐ 2026-11-05（P1-3）：族默认动作包（基线建议 ✓ 非强制；人读版见 tone-families.md）
        "default_baseline": {
            "filter": "电影/青橙/灰调系**低强度**滤镜 1 个，可少调色（⛔ 不用故障/爆闪/放大镜）",
            "transition": "仅叠化",
            "animation": "渐显/照片回忆（文字可用情绪加载），不做弹跳",
            "intensity": "克制",
            "pip": False,
        },
    },
    "复古胶片": {
        "filter": ['VHS_III', '喜庆胶片', '复古工业', '富士CC_II', '旧时代I', '港风', '褪色', '反差富士', '古早复古', '古早宝丽来', '古早感胶片', '圣诞拍立得', '圣诞胶片', '宝丽来SX70', '富士CC_I', '富士NC_I', '富士NC_II', '富士NC_III', '富士NN', '富士XT5', '富士x100', '富士蓝', '富士蓝II', '富士青', '怀旧', '撕拉拍立得', '旧时代II', '柯达金200', '毕业胶片', '海边胶片', '港风复古', '港风夜景', '热显宝丽来', '秋田胶片', '经典港风', '胶片微曝', '英伦复古', '褪色胶卷', '雪地胶片', '雪地胶片II', '雪地胶片III', '青春胶片', '高清黑白', '黑白记忆'],
        "effect": ['变黑白', '哈苏胶片', '噪点', '回忆胶片', '复古DV', '复古DV_II', '复古DV_III', '复古DV_IV', '复古发光', '复古多格', '复古弹窗_I', '复古弹窗_II', '复古漫画', '复古碎钻', '录像带', '录像带_II', '录像带_III', '怀旧边框', '怀旧边框_II', '漏光噪点', '白噪点边框', '粉红老电视', '老照片', '老照片_II', '老照片_III', '老电影', '老电影_II', '老电视卡顿', '胶片', '胶片_II', '胶片_III', '胶片_IV', '胶片显影', '胶片框', '胶片框_II', '胶片框_III', '胶片漏光', '胶片漏光_II', '胶片连拍', '荧幕噪点', '荧幕噪点_II', '黑白VHS', '黑白三格', '黑白漫画', '黑白漫画_II', '黑白线描', '黑色噪点', '黑色老电视', '三段式黑白', '噪点屏闪', '复古半调', '复古彩虹', '复古拼贴', '复古撕纸', '复古电视', '复古电视机', '复古紫调', '复古红调', '复古辉光', '复古边框'],
        "font": ['古典体', '港风繁体'],
        "transition": ['复古放映', '复古叠影', '复古放映_II', '复古漏光', '复古漏光_II', '复古胶片', '旧胶片', '旧胶片_II', '胶片切闪', '胶片定格', '胶片擦除', '胶片融化', '胶片闪光', '黑白摇镜'],
        "animation": ['录像带分屏', '老电视', '黑白画中画', '复古打字机', 'VHS', '复古涂鸦'],
        "audio_effect": ['复古收音机', '复古收音机2', '复古电视', '老式电话'],
        # ⭐ 2026-11-05（P1-3）：族默认动作包（基线建议 ✓ 非强制；人读版见 tone-families.md）
        "default_baseline": {
            "filter": "胶片/港风/富士系统一滤镜 1 个（⛔ 不用现代故障/霓虹扫描）",
            "transition": "复古放映/漏光/胶片类",
            "animation": "录像带/打字机/分屏类族内动画",
            "intensity": "克制",
            "pip": "允许族内黑白画中画",
        },
    },
}

# 槽位 → 草稿 JSON 里的读取位置（§7.1② 判据用；字段名已对真机草稿实测）


PACING_MAX_PER_SEC = {"fast": 3.0,   # 实测最高 1.90（真机十秒卡点短片）→ ×1.6；语义：每段约 3 个变化点
                      "mid": 1.5,    # 实测最高 0.93（主题分段Vlog 30s/17 段/转场16+特效12）→ ×1.6
                      # ⚠️ 2026-10-16 真机上调 0.5→0.8：用户明确要「慢节奏、有呼吸感」的 15s Vlog
                      #    真机跑到 0.47/秒（占旧上限 93%，离误报只差一点）⇒ 留余量
                      "slow": 0.8}   # 实测最高 0.47（真机十五秒慢节奏Vlog）→ ×1.7
PACING_MIN_CHANGES = 4       # 绝对量门槛：变化点少于 4 个不判（小分母下"率"是噪声）
PACING_MIN_SECONDS = 3.0     # 成片短于 3s 不判：率的分母太小，噪声大
PACING_TIER_HINT = {
    "fast": "快切档（平均镜头 <1.5s）：转场故障/硬切，动画用冲击类；特效仍按内容，⛔ 不因快切自动加（硬切/节奏本身就是手段）",
    "mid": "中速档（1.5–3s）：转场叠化/滑动，动画渐显/滑动，特效密度中等",
    "slow": "慢档（>3s）：转场渐显渐隐，动画轻微放大/渐显，特效要克制",
}


def _pacing_stats(content: dict) -> dict:
    """从落盘 JSON 算节奏指标。字段名按**实测**（23 个草稿）：materials 下是
    `transitions` / `effects` / `filters` —— ⚠️ 不是 `video_effects`。"""
    clips, ends = [], []
    for _name, track in _iter_tracks(content):
        if (track or {}).get("type") != "video":
            continue
        for seg in (track or {}).get("segments") or []:
            tr = (seg or {}).get("target_timerange") or {}
            d, st = tr.get("duration"), tr.get("start")
            if isinstance(d, (int, float)) and d:
                clips.append(int(d))
            if isinstance(st, (int, float)) and isinstance(d, (int, float)):
                ends.append(int(st) + int(d))
    mats = content.get("materials") or {}
    def _n(k):
        v = mats.get(k)
        return len(v) if isinstance(v, list) else 0
    # ⚠️ 特效在 JSON 里有**两个**键，必须都数（2026-10-16 实测）：
    #    `draft.add_effect(VideoSceneEffectType…)` → `materials.video_effects`（本次诊断实测）
    #    而真实草稿里出现的是 `materials.effects`（23 个真实草稿实测）
    #    ⇒ 只认一个必漏。这里把所有含 "effect" 的 materials 键一律计入。
    effects = sum(_n(k) for k in mats if "effect" in str(k).lower())
    transitions, filters = _n("transitions"), _n("filters")
    changes = transitions + effects + filters
    real_us = max(ends) if ends else int(content.get("duration") or 0)
    return {"sec": real_us / 1_000_000 if real_us else 0.0,
            "clips": len(clips),
            "avg": (sum(clips) / len(clips) / 1_000_000) if clips else 0.0,
            "transitions": transitions, "effects": effects,
            "filters": filters, "changes": changes}


def json_pacing(content: dict, allow: bool = False) -> "list[str]":
    """§7.5 节奏-密度映射：**只给建议，绝不判失败**（审美判断，设计文档 §7.5 落点 ① 代码）。

    ⛔ 方向只有一个：**过密**才提醒。**不判"过疏"** —— 硬切（0 个转场）在设计原表里
    就是快切档的合法选项（实测 `鼓点卡点成片` 20 段 0 转场），判"太少"必误伤。
    ⛔ 判据不得比现实更严（见速查版 §二.坑-33）：阈值取实测最高值 × 充足余量，
       23 个真实草稿**全部不触发**（已用脚本复核）。
    """
    if allow:
        return []
    s = _pacing_stats(content)
    if s["sec"] < PACING_MIN_SECONDS or s["clips"] < 1 or not s["avg"]:
        return []
    if s["avg"] < 1.5:
        tier = "fast"
    elif s["avg"] <= 3:
        tier = "mid"
    else:
        tier = "slow"
    cap = PACING_MAX_PER_SEC[tier]
    dens = s["changes"] / s["sec"]
    if dens <= cap or s["changes"] < PACING_MIN_CHANGES:
        return []
    return [
        f"pacing_dense tier={tier} 平均镜头{s['avg']:.2f}s 变化密度{dens:.2f}/秒 > 上限{cap}"
        f"（成片{s['sec']:.1f}s，转场{s['transitions']}+特效{s['effects']}+滤镜{s['filters']}"
        f"={s['changes']} 个）。修法：① 减到 ≤{int(cap * s['sec'])} 个变化点，或 "
        f"② 把平均镜头切短到该档上限内再上这么多。{PACING_TIER_HINT[tier]}"
    ]


def json_pacing_guidance(content: dict) -> str:
    """无论过不过密，都给出**本片档位**对应的语法建议（把 §7.5 的知识交到模型手里）。"""
    s = _pacing_stats(content)
    if s["sec"] < PACING_MIN_SECONDS or not s["avg"]:
        return ""
    tier = "fast" if s["avg"] < 1.5 else ("mid" if s["avg"] <= 3 else "slow")
    return f"pacing_tier={tier} 平均镜头{s['avg']:.2f}s 变化密度{s['changes'] / s['sec']:.2f}/秒（上限{PACING_MAX_PER_SEC[tier]}）── {PACING_TIER_HINT[tier]}"


# ── 想法 1「类型化剪辑规约层」（2026-10-23 首落地）：调用方分类器 + 类型×节奏期望 ──────────
#    文档真源：`01-迭代计划\AJ-智能剪辑工作流-类型规约与样片同款.md` §1（v2，按实测修订版）
#    ⛔ 两条形态红线（§1.1 对 §12「明确不做的事」的规避）：
#      ① **只给规定、不给做法** ⇒ 本层只出「节奏/结构不变量」的判据与提示；审美参考（词汇集合）
#         在 `references/genres.md`，且那份文件里**不许出现具体特效名/转场名/单点时长值**；
#      ② ⛔ **不落「固定风格预设」**（§12 L1541 否决的 8~12 个套餐）⇒ 本层不含任何特效/转场照抄清单。
#    ⭐ §1.2 落点原则：**可校验的那一半必须落在调用方**（零 token、必然生效；提示词级规则生效靠概率）。
#    ⭐ **类型 × 情绪族正交**：类型定「节奏/结构不变量」（本段 + `json_genre_*`），
#       族定「词汇选择」（§7.2 `TONE_FAMILIES` + §7.1② 关系约束）；⛔ 两者不许互相顶替。
#    ⚠️ 量纲纪律（§1.2/§1.5 的实测修正）：本层所有「带」都与 `PACING_MAX_PER_SEC` **同量纲**
#       = **变化点（转场+特效+滤镜）密度/秒**；⛔ **不是「平均片段长秒」** —— v2 文档原句
#       「平均片段长 0.3~0.8s」是**量纲错误**（按「每段约 3 个变化点」折算 = 3.75~10/秒，比 fast
#       上限 3.0 高 1.25~3.3 倍，也远超实测最高 1.90）⇒ 该区间**不可直接落数**，⛔ 不许照抄。
GENRE_DISPLAY = {"卡点混剪": "卡点混剪", "旁白口播": "旁白/口播"}
GENRE_TRIGGERS = {
    # 用户原话里出现即**候选**（真正分类还要过素材统计那一关，见 `classify_genre`）。
    # ⛔ 触发词里**不含「配音」** —— 用户已裁决：本产品不生成 TTS 音轨（§23.103.3 已删该词）。
    "卡点混剪": ("卡点", "踩点", "beat", "快闪"),
    "旁白口播": ("口播", "解说", "旁白", "文案"),        # 「文案」已覆盖「口播文案」
}
GENRE_PACING = {
    # 类型 → **期望档（规范量：「该类型该多快」）+ 合规带上限**。
    # ⚠️ **不新造数字**：两条上限直接取已按「阈值 = 实测最高值 × 充足余量」校准过的三档上限
    #    （fast 3.0 = 实测最高 1.90×1.6 · mid 1.5 = 实测最高 0.93×1.6，见 L830-834）⇒ 新带自动继承
    #    那条既有纪律；现存真实草稿里**没有任何一条**会被它们触发（校准表见档案 §23.104）。
    # `calm_note`：成片**比该类型期望更慢**时是否给一句类型提示（仍是 advisory，⛔ 不进 assert）：
    #   卡点混剪 = True，且**只在跨两档（期望 fast ↔ 实际 slow）时**说 —— fast→mid 那一档是合法区间；
    #   旁白口播 = False —— ⛔ 口播长镜头是常态，说它「慢」就是判「过疏」（L880-881 明令不许）。
    "卡点混剪": {"tier": "fast", "cap": PACING_MAX_PER_SEC["fast"], "calm_note": True},
    "旁白口播": {"tier": "mid", "cap": PACING_MAX_PER_SEC["mid"], "calm_note": False},
}
GENRE_TIER_RANK = {"fast": 0, "mid": 1, "slow": 2}
GENRE_BEAT_MIN_ONSETS = 2      # 卡点混剪：音频素材至少能给 2 个 onset 才算「素材侧支持」
GENRE_SILENCE_MIN_S = 0.5      # 旁白口播：单段静音短于此不报（探针已留 0.1s 保护垫）


def _pacing_tier_of(avg: float) -> str:
    """平均镜头长 → 三档（口径与 `json_pacing` 内联的那三行**逐字一致**）。

    ⚠️ 这条重复是**刻意**的：`json_pacing` 的签名/行为/阈值一个字都不许改（§1.5 的代码核对结论），
       所以不能把它的内联判断抽成公共函数。⇒ 改一处必须同步改另一处；回归用例
       `T5_类型档位口径同源` 会对着 `json_pacing_guidance` 打出的 `pacing_tier=` 逐个比。
    """
    return "fast" if avg < 1.5 else ("mid" if avg <= 3 else "slow")


def _genre_material_state(genre: str, materials) -> "tuple[str, str]":
    """素材统计对某个类型的佐证状态：support / conflict / unknown（**不确定一律 unknown**）。"""
    mats = [m for m in (materials or []) if isinstance(m, dict)]
    if not mats:
        return "unknown", "素材统计缺席（探针没跑）⇒ 只按词表判定"
    audio = [m for m in mats if (m or {}).get("kind") == "audio"]
    if genre == "卡点混剪":
        best = max([len(((m.get("beats") or {}).get("onsets")) or []) for m in audio] or [0])
        if best >= GENRE_BEAT_MIN_ONSETS:
            return "support", f"素材侧支持：音频里最多 {best} 个节拍点（可直接做卡点）"
        if audio:
            return "conflict", (f"素材侧冲突：有 {len(audio)} 个音频素材但节拍点最多只有 {best} 个"
                                f"（<{GENRE_BEAT_MIN_ONSETS}）")
        return "conflict", "素材侧冲突：素材里一条音频都没有 ⇒ 卡点片没有可卡的点"
    if genre == "旁白口播":
        if audio:
            silent = sum(1 for m in audio if ((m.get("beats") or {}).get("silence_segments")))
            extra = f"，其中 {silent} 个带静音段（正好要删）" if silent else ""
            return "support", f"素材侧支持：有 {len(audio)} 个音频素材{extra}"
        return "conflict", ("素材侧冲突：素材里一条音频都没有（本类的调用方保证项是「先删静音段」，"
                            "没有音轨就无据可依）")
    return "unknown", ""


_GENRE_CLAUSE_BREAKS = "，,。.！!？?；;、\n"
_GENRE_NEG_BEFORE = ("不要", "不想", "不用", "不必", "不许", "不准", "不能", "禁止", "拒绝",
                     "去掉", "去除", "删除", "避免", "少用", "别用", "别做", "别加", "别搞",
                     "别弄", "别整", "别给我", "不喜欢", "没有", "不是")
_GENRE_NEG_AFTER = ("不好", "不行", "不喜欢", "不爱", "难看", "太差", "受不了", "不要",
                    "禁止", "拒绝", "去掉", "删掉", "不算", "不想要", "别扭")
# 转折词之后的否定作废（「不要快闪，但是保留卡点」⇒「卡点」不算被否定）
_GENRE_CONTRASTS = ("但是", "但", "不过", "而是", "改用", "换成", "改成", "改为", "只保留", "保留")


def _genre_clause(low: str, pos: int) -> "tuple[int, int]":
    """触发词所在分句的 [起, 止)（分句只按标点切，⛔ 不按空格切：中文原话本来就少空格）。"""
    s = pos
    while s > 0 and low[s - 1] not in _GENRE_CLAUSE_BREAKS:
        s -= 1
    e = pos
    while e < len(low) and low[e] not in _GENRE_CLAUSE_BREAKS:
        e += 1
    return s, e


def _genre_hit_negated(low: str, pos: int, word: str) -> bool:
    """这一处触发词是否处在**否定语境**里（只看同一个分句 ✓）。

    ⭐ 真机实测（2026-11-06）：原话「不要快闪，快闪太不好了」被纯子串匹配判成「卡点混剪 / fast」
       ⇒ 用户明确**拒绝**的风格反而成了剪辑规约的依据 ✗。两条判据：
      ① 词前有否定词（且其后没有转折词把语义掰回来）⇒ 否定；
      ② 词后紧跟负面评价（「太不好了」「难看」…）⇒ 否定（「快闪太不好了」这种后置否定也要认 ✓）。
    """
    s, e = _genre_clause(low, pos)
    head = low[s:pos]
    last_neg = max((head.rfind(w) + len(w) for w in _GENRE_NEG_BEFORE if head.rfind(w) >= 0),
                   default=-1)
    last_inv = max((head.rfind(w) + len(w) for w in _GENRE_CONTRASTS if head.rfind(w) >= 0),
                   default=-1)
    if last_neg > last_inv:
        return True
    tail = low[pos + len(word):e]
    return any(w in tail for w in _GENRE_NEG_AFTER)


def _genre_hits(low: str) -> "tuple[dict, list]":
    """触发词命中表（**剔除否定语境**）→ `({类型: [词]}, [被否定的词])`。

    同一个词在别处有**未被否定**的出现 ⇒ 仍算命中 ✓；全部分句都处于否定语境 ⇒ 不算 ✗。
    """
    hits, denied = {}, []
    for genre, words in GENRE_TRIGGERS.items():
        for w in words:
            kept = False
            at = low.find(w)
            while at >= 0:
                if _genre_hit_negated(low, at, w):
                    if w not in denied:
                        denied.append(w)
                else:
                    kept = True
                at = low.find(w, at + len(w))
            if kept:
                hits.setdefault(genre, []).append(w)
    return hits, denied


def classify_genre(text: str, materials=None) -> dict:
    """调用方侧**内容类型判定**（零 token、必然生效；§1.4③：分类器跑在调用方）。

    ⭐ 判据 = **词表（剔除否定语境）+ 素材统计**：触发词命中**唯一**一条类型、且素材统计
    **不冲突** ⇒ 分类；两条类型的触发词同时命中（混合需求）/ 素材统计明确冲突 / 没有触发词
    ⇒ `genre=""`（**通用路径**）。

    ⛔ **宁可未分类，不可错分类**（§1.4③）：未分类只是少一层 advisory，错分类会误伤。
    ⛔ **绝不问用户**（§1.3：阻塞式结构选择题=画幅/平台/节奏 已被反范围否决，不得复活）⇒
       本函数只返回结论，**不产生任何提问**；画幅、市场维度都不参与类型判定。
    ⛔ 类型与情绪族（§7.2）**正交**，本函数不碰 `TONE_FAMILIES`。
    """
    low = str(text or "").lower()
    hits, denied = _genre_hits(low)

    def _out(genre: str, evidence: "list[str]") -> dict:
        return {"genre": genre, "display": GENRE_DISPLAY.get(genre, ""),
                "decided": bool(genre), "evidence": evidence}

    if not low.strip():
        return _out("", ["需求原话缺席（脚本没写 AJ_REQUEST）⇒ 未分类，走通用路径"])
    if not hits:
        if denied:
            return _out("", [f"触发词只出现在否定句里（{'、'.join(denied)}）"
                             f"⇒ 不计入，未分类，走通用路径（⛔ 不追问用户）"])
        return _out("", ["需求里没有类型触发词 ⇒ 未分类，走通用路径（⛔ 不追问用户）"])
    if len(hits) > 1:
        shown = "；".join(f"{g}={('、'.join(ws))}" for g, ws in sorted(hits.items()))
        return _out("", [f"两条类型的触发词同时命中（{shown}）⇒ 混合需求，按通用路径处理"])
    genre = sorted(hits)[0]
    state, note = _genre_material_state(genre, materials)
    if state == "conflict":
        return _out("", [f"触发词命中「{genre}」（{'、'.join(hits[genre])}），但{note}"
                         f" ⇒ **宁可未分类**，走通用路径（⛔ 不追问用户）"])
    ev = [f"触发词命中「{genre}」：{'、'.join(hits[genre])}"]
    if denied:
        ev.append(f"「{'、'.join(denied)}」出现在否定句里 ⇒ 不计入")
    ev.append(note)
    return _out(genre, ev)


def genre_report_fields(g: dict) -> dict:
    """分类结论 → `[AJ] genre …` 的字段（模型与回归都按这些字段读）。

    ⚠️ 节奏期望的字段名是 **`pace`** 而不是 `tier`（2026-11-06）：next35 起调用方已不再给模型
       分档，「tier=」这个词只该出现在内部实现里 ⇒ 打给模型看的行里出现它就会被读成模型档位。
    """
    genre = (g or {}).get("genre") or "none"
    exp = GENRE_PACING.get(genre) or {}
    return {"genre": genre, "pace": exp.get("tier") or "-", "band": exp.get("cap") or "-",
            "decided": "yes" if (g or {}).get("decided") else "no",
            "evidence": "；".join((g or {}).get("evidence") or [])}


def json_genre_pacing(content: dict, genre: str, allow: bool = False) -> "list[str]":
    """想法 1 §1.5：**期望档（genre = 规范量「该多快」）vs 实际档（成片反推 = 描述量「剪成多快」）**。

    ⛔ 只出 **advisory**（warn）：本函数**不进** `ALL_CHECKS`、**不影响 rc**；
    ⛔ **不改动、不替代** `json_pacing`（它的签名/行为/阈值一个字都不许改）—— 照 §1.5 的代码核对，
       让 `json_pacing` 按类型取带会让「档位与成片脱钩」，破坏已验收的节奏判断。
    ⛔ 方向纪律（L880-881）：**只判「过密」**。成片比该类型期望更密 ⇒ 报；「更慢」⇒ 只有
       `calm_note` 的类型（卡点混剪）**且跨两档**时给一句类型提示，文案自陈「不是判据」。
    ⚠️ 单位与 `PACING_MAX_PER_SEC` **同量纲**（变化点密度/秒，⛔ 不是平均片段长秒）；
       上限直接取既有三档上限，**不新造数字**。
    """
    if allow:
        return []
    exp = GENRE_PACING.get(str(genre or "").strip())
    if not exp:
        return []                                  # 未分类 / 未知类型 ⇒ 一个字都不说（通用路径）
    s = _pacing_stats(content)
    if s["sec"] < PACING_MIN_SECONDS or s["clips"] < 1 or not s["avg"]:
        return []                                  # 与 json_pacing 同门槛（分母太小不判）
    tier, want, cap = _pacing_tier_of(s["avg"]), exp["tier"], exp["cap"]
    dens = s["changes"] / s["sec"]
    head = (f"genre_pacing 类型「{GENRE_DISPLAY.get(genre, genre)}」期望{want}档"
            f"（合规带上限 {cap} 变化点/秒），成片实际是{tier}档"
            f"（平均镜头{s['avg']:.2f}s、变化密度{dens:.2f}/秒；成片{s['sec']:.1f}s／{s['clips']}段）")
    if GENRE_TIER_RANK[tier] < GENRE_TIER_RANK[want] or dens > cap:
        return [f"{head} ⇒ 比该类型期望**更密**。修法：① 把变化点（转场{s['transitions']}"
                f"+特效{s['effects']}+滤镜{s['filters']}={s['changes']} 个）减到 ≤{int(cap * s['sec'])} 个，"
                f"或 ② 先把镜头切长到{want}档再上这么多。⛔ 这是建议不是失败；有意为之就在脚本顶部写 "
                f"allow_genre_pacing = True（带 = 合规带 ≠ 目标带）"]
    if exp.get("calm_note") and GENRE_TIER_RANK[tier] - GENRE_TIER_RANK[want] >= 2:
        return [f"{head} ⇒ 卡点/快闪类通常切得比这快。**本句只提醒、不判失败**（不判「过疏」、不进任何"
                f"assert）：想要呼吸感就照现在剪，想贴近类型就把平均镜头压到 1.5s 以内；"
                f"想彻底安静就在脚本顶部写 allow_genre_pacing = True"]
    return []


def _used_facts_materials(content: dict, facts_materials) -> "list[dict]":
    """落盘 JSON 里**实际用到**的素材 → 它在事实里的那一条（与 `json_material_advice` 同一映射口径：
    先按归一化路径、再退回文件名）。"""
    by_key, by_name = {}, {}
    for m in (facts_materials or []):
        by_key[_path_key((m or {}).get("path"))] = m
        n = str((m or {}).get("name") or "").lower()
        if n:
            by_name.setdefault(n, m)
    out = []
    for k in json_used_materials(content):
        m = by_key.get(k) or by_name.get(k.rsplit("/", 1)[-1])
        if m and m not in out:
            out.append(m)
    return out


def json_genre_silence(content: dict, genre: str, facts_materials, allow: bool = False) -> "list[str]":
    """想法 1 §1.2：旁白/口播的**调用方保证项**「先删静音段（V0 `silence_segments`）再排节奏」。

    判据只用**已落盘的事实 + 草稿**，零推断：
      ① 那个素材真的进了成片（`materials.*[].path` ↔ 段落 `material_id`）；
      ② 段落的 `source_timerange` 与事实里的静音段有 ≥ `GENRE_SILENCE_MIN_S` 的重叠
         ⇒ 那段静音确实还留在成片里（`beats.silence_segments` 已含 0.1s 保护垫，⛔ 别再加）。
    ⛔ 只出 advisory：不进 `ALL_CHECKS`、不影响 rc；素材没被用到 / 没有静音 / 静音太短 ⇒ 一个字不说。
    ⛔ 本函数**不做**配音、**不做**字幕生成（用户裁决）；它只判「静音删了没有」。
    """
    if allow:
        return []
    if str(genre or "").strip() != "旁白口播" or not facts_materials:
        return []
    used = _used_facts_materials(content, facts_materials)
    if not used:
        return []
    paths = {}
    for key in ("videos", "audios", "images"):
        for m in ((content or {}).get("materials") or {}).get(key) or []:
            if (m or {}).get("id") and (m or {}).get("path"):
                paths[m["id"]] = _path_key(m["path"])
    ranges = {}
    for _name, track in _iter_tracks(content):
        for seg in (track or {}).get("segments") or []:
            key = paths.get((seg or {}).get("material_id"))
            src = (seg or {}).get("source_timerange") or {}
            st, du = src.get("start"), src.get("duration")
            if not key or not isinstance(st, (int, float)) or not isinstance(du, (int, float)):
                continue
            ranges.setdefault(key, []).append((st / 1_000_000, (st + du) / 1_000_000))
    hits = []
    for m in used:
        segs = ranges.get(_path_key(m.get("path"))) or []
        if not segs:
            continue
        for iv in ((m.get("beats") or {}).get("silence_segments") or []):
            try:
                a, b = float(iv[0]), float(iv[1])
            except (TypeError, ValueError, IndexError):
                continue
            over = max(min(b, e) - max(a, s) for s, e in segs)
            if over >= GENRE_SILENCE_MIN_S:
                hits.append((over, a, b, str(m.get("name") or "素材")))
    if not hits:
        return []
    hits.sort()
    keep = sum(h[0] for h in hits)
    worst = hits[-1]
    return [f"genre_silence 口播类**先删静音段再排节奏**：成片里仍留着 {len(hits)} 段静音"
            f"（合计 {keep:.1f}s，最长 {worst[0]:.1f}s @{worst[1]:.1f}–{worst[2]:.1f}s，素材「{worst[3]}」）"
            f" ⇒ 切点直接躲开 `AJ_FACTS` 里 `beats.silence_segments` 给出的区间（已留 0.1s 保护垫，"
            f"⛔ 别再自己加）；⛔ 本句不是失败，有意保留停顿就写 allow_genre_silence = True"]


# ══ ⭐ §23.116 想法 2 第 2 轮：样片画像 → **同款要求** 与 **偏差对比检查**（建议型）══════════
#   文档真源：`AJ-OPEN-ITEMS.md` 的 P2（画像进事实 / 照画像生成 / 偏差对比检查）。
#   ⛔ 三条纪律：
#     ① **模型只转述用户原话，判定在调用方代码里**（与 §5 分级器、§7.1② `TONE_FAMILY` 同一个契约）
#        ⇒ 样片路径从 `AJ_REQUEST` 里解析，⛔ 不加技术菜单、⛔ 不让用户写配置；
#     ② 偏差对比**只出 advisory**（⛔ 不进 `ALL_CHECKS`、⛔ 不影响 rc、⛔ 不判失败）；
#     ③ 判偏离的**尺度全部从样片自己 / 成片自己推**（分位 / 事件粒度 / 自身段落宽 / 词面重合）
#        ⇒ 本轮**没有新拍任何审美阈值**（对"判据不许放宽"的对称要求）。
SAMPLE_EXT = (".mp4", ".mov", ".mkv", ".avi", ".flv", ".webm", ".m4v", ".wmv", ".mpg", ".mpeg",
              ".ts")     # ⚠️ 与 `aj_probe.VIDEO_EXT` 同一份名单（⛔ 不 import aj_probe：会成环）
SAMPLE_MARK_WORDS = ("照", "参考", "仿", "像", "同款", "样片", "风格", "按", "模板", "模版")
SAMPLE_NAME_HINTS = ("样片", "参考", "同款", "模板", "模版", "sample", "ref")
SAMPLE_MARK_WINDOW = 8      # 路径前后这么多个字符里出现标记词 ⇒ 认成「被点名的样片」
SAMPLE_EVENT_GRAIN = 2      # 判偏离的**事件粒度**：单个事件是这里最小可分辨单位 ⇒ 差 1 个不算
                            # 「不同风格」，差 ≥2 个才算（⛔ 这条不是审美阈值，是计数粒度）
SAMPLE_UNIFORM_SPAN_S = 0.1 # 样片段落 p10~p90 窄于此值 ⇒ 视为「镜头近乎等长」：
                            # 此时区间退化成点值，**不能**拿来推算成片段数/段均目标（真机：8 刀全 0.6s）


# ⭐ §23.131（F9/G1，2026-10-27 真机用例 6）：原话**只说了「照样片」**时，从素材夹认那**唯一**一支 ✓
SAMPLE_BY_NAME_WORDS = ("样片", "参考片", "参考视频", "同款样片", "样片同款")


def _sample_from_folder(text, folder_videos) -> dict:
    """原话点名了「样片」而**没给路径**时，从素材夹候选里认唯一那一支 ✓（纯函数 ⇒ 可单测 ✓）。

    ⛔ 两条**不许放宽**的边界：① 素材夹里**两个以上**带样片字样 ⇒ 说分不清、**列候选**
    （⛔ 绝不挑第一个 ✗）；② 一个都没有 ⇒ 返回空 ✓（⛔ 不拿随便一个视频顶替 ✗）。
    """
    t = str(text or "")
    if not any(w in t for w in SAMPLE_BY_NAME_WORDS):
        return {"path": "", "why": "", "candidates": []}
    cands = []
    for p in (folder_videos or []):
        s = str(p or "")
        if not s:
            continue
        try:
            name = Path(s).name.lower()
        except Exception:                                       # noqa: BLE001
            name = s.lower()
        if any(h in name for h in SAMPLE_NAME_HINTS) and s not in cands:
            cands.append(s)
    if len(cands) == 1:
        return {"path": cands[0], "candidates": cands,
                "why": "原话说了「照样片/样片」而**没给路径** ⇒ 素材夹里唯一一支名字带样片的就是它"}
    if len(cands) > 1:
        return {"path": "", "candidates": cands,
                "why": (f"原话说了样片、没给路径，而素材夹里有 {len(cands)} 个名字带样片的文件 ⇒ "
                        f"**分不清是哪一支**（⛔ 不猜）→ 请写成「照 <完整路径> 剪…」")}
    return {"path": "", "candidates": [],
            "why": "原话说了样片，但素材夹里没有任何名字带样片/参考的文件 ⇒ 画像不可得"}


def parse_sample_path(text, is_file=None, folder_videos=None) -> dict:
    """从**用户原话**里解析样片路径（纯函数 + 可注入的存在性判据 ⇒ 可单测）。

    ⭐ 用户侧形态（已定）：用户只说一句话，样片以**路径**出现在请求里，例如
       「照 `D:\\materials\\sample.mp4` 剪一个快闪卡点混剪，素材用 D:\\materials，音乐用 music.wav」。
    ⛔ 四条纪律（**宁可判不出，不可猜错**）：
      ① 只认**盘上真的存在**的视频文件（`is_file` 可注入 ⇒ 单测不碰磁盘）；
      ② 路径**从尾部回修**到已知视频后缀：先贪心匹配，再裁到最后一个后缀处
         ⇒ 即使写成「…\\样片.mp4剪一个」也能切对（中文紧跟在路径后面是常态）；
      ③ 多个候选 ⇒ 只看「被点名的」（路径附近 `SAMPLE_MARK_WINDOW` 个字符里有标记词，
         或**文件名**里带 `SAMPLE_NAME_HINTS`）；**再分不清就如实说分不清**（列候选，⛔ 不挑第一个）；
      ④ 原话里没说样片 ⇒ 空路径 + 理由（⛔ 不把素材夹里某个视频当成样片）。
    ⭐ ⑤ §23.131（F9/G1，2026-10-27 真机用例 6 修）：**「照样片」是一条常态说法** ✓ ——
       用户只说「照样片…」，原话里**没有路径** ✗ ⇒ 那时（且只有那时）才看**素材夹**：
       `folder_videos` 里**唯一**一个文件名带「样片/参考」的视频 ⇒ 就是用户说的那一支 ✓
       （真机那一轮模型没有这条路 ✓ 只好**去读图**才知道样片是什么 ✗，而读的那 3 张帧
       **不在发放清单里** ✗ ⇒ 越界与"看不到样片内容"是同一个病的两面 ✓）。
    ⛔ 纪律不变：**两个以上带样片字样 ⇒ 仍然说分不清** ✗（绝不挑第一个 ✗）；素材夹里没有 ⇒
       照旧不画像 ✓（⛔ 不拿随便一个视频顶替 ✗ —— 那条纪律是对的 ✓，这里只放宽"名字就叫样片"这一种 ✓）。
    """
    import re
    t = str(text or "")
    if is_file is None:
        def is_file(p):                                          # noqa: E306
            return Path(p).is_file()
    hits, seen = [], set()
    for m in re.finditer(r"(?:[A-Za-z]:[\\/]|\\\\)[^\s，。、；：！？「」『』（）()【】\[\]{}<>|]+", t):
        raw = m.group(0)
        low = raw.lower()
        cut = max([low.rfind(e) + len(e) for e in SAMPLE_EXT if low.rfind(e) >= 0] or [0])
        if not cut:
            continue                                # ② 结尾不是视频后缀（目录/其它文件）⇒ 不算候选
        path = raw[:cut]
        key = _path_key(path)
        if key in seen:
            continue
        seen.add(key)
        ctx = t[max(0, m.start() - SAMPLE_MARK_WINDOW): m.start() + cut + SAMPLE_MARK_WINDOW]
        by_name = any(h in Path(path).name.lower() for h in SAMPLE_NAME_HINTS)
        hits.append({"path": path, "context": ctx, "marked": bool(
            by_name or [w for w in SAMPLE_MARK_WORDS if w in ctx]), "marked_by_name": by_name})
    exists = [h for h in hits if is_file(h["path"])]
    missing = [h["path"] for h in hits if h not in exists]
    out = {"path": "", "why": "", "candidates": [h["path"] for h in hits],
           "exists": [h["path"] for h in exists], "missing": missing, "marked": []}
    if not hits:
        # ⑤ §23.206（2026-11-03 真机）：用户原话只说**文件名**（「先分析 样片.mp4 的剪辑手法」），
        #   文件就在**当前素材夹**里 —— 旧实现只认带盘符的路径 ⇒ 判不出 ⇒ 模型只好手跑 `--sample`
        #   （那条路不写事实）⇒ 画像进不了事实。这里按**同名且唯一**解析：先当前目录，再素材夹同名；
        #   ⛔ 纪律不变：同名两支 / 都找不到 ⇒ 如实说，绝不用别的视频顶替。
        _bare, _seen_names = [], set()
        for m2 in re.finditer(r"[^\s，。、；：！？「」『』（）()【】\[\]{}<>|\\/]+", t):
            raw = m2.group(0)
            low = raw.lower()
            cut = max([low.rfind(e) + len(e) for e in SAMPLE_EXT if low.rfind(e) >= 0] or [0])
            if not cut:
                continue
            name = raw[:cut]
            if ":" in name or name.lower() in _seen_names:
                continue
            _seen_names.add(name.lower())
            _bare.append(name)
        if _bare:
            _ok = []
            for name in _bare:
                try:
                    if is_file(name):
                        _ok.append({"name": name, "path": str(Path(name).resolve())})
                except OSError:
                    continue
            if len(_ok) == 1:
                out["path"] = _ok[0]["path"]
                out["why"] = f"原话里点名了文件名「{_ok[0]['name']}」→ 按**当前目录里的同名文件**算画像"
                out["candidates"] = _bare
                return out
            if len(_ok) > 1:
                out["why"] = (f"原话里点名了 {len(_ok)} 个**存在**的视频文件名 → "
                              f"**分不清哪个是样片**（⛔ 不猜）→ 请把样片写成「照 <路径> 剪…」这一种说法")
                out["candidates"] = _bare
                return out
            # 当前目录没有 ⇒ 再看素材夹里**同名**的那一支（⛔ 只认同名，不拿别的顶替）
            _names = {n.lower() for n in _bare}
            _by_folder = _sample_from_folder(t, folder_videos)
            _fp = _by_folder.get("path") or ""
            if _fp and Path(_fp).name.lower() in _names:
                out["path"] = _fp
                out["why"] = f"原话里点名了文件名「{Path(_fp).name}」→ 按**素材夹里的同名文件**算画像"
                out["candidates"] = _bare
                return out
            out["why"] = (f"原话里点名了视频文件名（{'、'.join(_bare[:3])}），"
                          f"但**当前目录/素材夹里都没有同名文件** → 画像不可得")
            out["candidates"] = _bare
            return out
        out["why"] = ("原话里没有出现**视频文件路径**（只认盘上存在的视频文件）→ "
                      "⛔ 不把素材夹里的某个视频当样片")
        _by_folder = _sample_from_folder(t, folder_videos)
        if _by_folder.get("path"):
            out["path"] = _by_folder["path"]
            out["why"] = _by_folder["why"]
            out["by_folder"] = _by_folder["path"]
        elif _by_folder.get("why"):
            out["why"] = _by_folder["why"]
            out["candidates"] = _by_folder["candidates"]
        return out
    if not exists:
        out["why"] = f"原话里有 {len(hits)} 个视频路径，但**盘上一个都不存在** → 画像不可得"
        return out
    marked = [h for h in exists if h["marked"]]
    out["marked"] = [h["path"] for h in marked]
    if len(marked) == 1:
        out["path"] = marked[0]["path"]
        out["why"] = ("被点名（路径附近有「照/参考/同款/样片…」或文件名里带样片字样）"
                      if not marked[0]["marked_by_name"] else "文件名里就带样片/参考字样")
        return out
    if len(exists) == 1:
        out["path"] = exists[0]["path"]
        out["why"] = "原话里只有一个存在的视频文件 → 按它算画像"
        return out
    out["why"] = (f"原话里有 {len(exists)} 个存在的视频文件、其中被点名的 {len(marked)} 个 → "
                  f"**分不清哪个是样片**（⛔ 不猜）→ 请把样片写成「照 <路径> 剪…」这一种说法")
    return out


def sample_compact_from_facts(facts) -> "dict | None":
    """事实里的精简画像（`aj-facts.json` 的新键 `sample`）；没有/不是对象 ⇒ None。"""
    s = (facts or {}).get("sample")
    return s if isinstance(s, dict) and s.get("rhythm") else None


def sample_genre_conflict(sample: dict, genre: str, facts_materials=None) -> "list[str]":
    """样片画像 vs 类型化剪辑规约（`GENRE_PACING`）：**一致就说一致，冲突就如实说冲突**。

    ⭐ 用户口径：**不冲突时以样片画像为准**；**冲突时如实提示冲突**（⛔ 不许静默取一个）。
    ⛔ advisory（不进 `ALL_CHECKS`、不影响 rc）；未分类 ⇒ 只说「以样片画像为准」这一句。
    ⭐ §23.154（L3）：再加一条**语音落差** —— 「素材有人声、样片没测到人声」（或反之）。
       这一条最容易悄悄错位：拿口播素材去照样片剪，节奏照的却是**纯画面/音乐片**的节拍。
    """
    band = (sample or {}).get("rhythm", {}).get("band")
    avg = (sample or {}).get("rhythm", {}).get("avg_shot_s")
    notes = []
    # ── 语音落差（与节奏档无关，单独判；两边都要有**实测**才说）──────────────────────────
    sp = (sample or {}).get("speech") or {}
    mats = [m for m in (facts_materials or []) if isinstance(m, dict)]
    voiced = [m for m in mats if (m.get("speech") or {}).get("has_speech")]
    if sp.get("available") and mats and not voiced:
        notes.append("sample_genre 语音落差：样片**有口播节奏**（字幕中位 "
                     f"{sp.get('cue_median_s')}s / 语速 {sp.get('cps')} 字/秒），"
                     f"而本轮 {len(mats)} 条素材**一条都没识别出人声** ⇒ 同款里的「字幕节奏/语速」"
                     "这一项**没法照**（素材里没人说话）；节奏按画面走，别硬凑口播密度")
    elif voiced and not sp.get("available"):
        notes.append("sample_genre 语音落差：本轮素材**有人声**（"
                     f"{len(voiced)} 条），而样片**没测到人声**（`speech.available=False`）"
                     "⇒ 同款的节奏是「纯画面/音乐」剪出来的，**别把它当口播节奏照抄**"
                     "（口播片的刀要跟着句子走，见 `references/speech.md`）")
    if not band:
        return notes
    exp = GENRE_PACING.get(str(genre or "").strip())
    head = (f"sample_genre 样片画像的节奏档 = {band}（段均 {avg}s）")
    if not exp:
        return notes + [f"{head}；本轮**没有类型分类** ⇒ 节奏**方向**以样片为参照，"
                        f"但它只是参照、⛔ 不是本轮规范量：段数/段均仍按内容与素材承载定，"
                        f"同款是手法方向，不是密度指标"]
    want = exp["tier"]
    if GENRE_TIER_RANK[band] == GENRE_TIER_RANK[want]:
        return notes + [f"{head}，与类型规约「{GENRE_DISPLAY.get(genre, genre)}」期望的 {want} 档**一致** ⇒ "
                        f"两条规约同向，照它们一起剪即可"]
    dense = GENRE_TIER_RANK[band] < GENRE_TIER_RANK[want]
    return notes + [f"{head}，而类型规约「{GENRE_DISPLAY.get(genre, genre)}」期望 {want} 档"
                    f"（合规带上限 {exp['cap']} 变化点/秒）⇒ ⚠️ **两条规约冲突**"
                    f"（样片{('更密' if dense else '更慢')}）。⛔ 不静默取一个：**节奏方向以样片为参照**"
                    f"（用户说的是「同样片」），但**内容与素材承载优先** ⇒ 段数/段均不照抄，"
                    f"类型那条只作参考，⛔ 它不判失败（要按类型剪就在脚本顶部写 allow_genre_pacing = True）"]


def _pacing_pct(values, q):
    """线性插值分位数（纯 Python，⛔ 不依赖 numpy）—— 算法与 `aj_probe._pct` **同一套**。

    ⚠️ 两处刻意各留一份实现：`aj_probe` 不能 import `aj_checks` 之外的新依赖，
       而 `aj_checks` 也不能 import `aj_probe`（会成环）⇒ 逐行等价的两份，改一处必须改另一处；
       回归用例 `SP2` 会拿同一组数对比两个实现的输出（防止它们漂移）。
    """
    xs = sorted(float(v) for v in (values or []))
    if not xs:
        return None
    if len(xs) == 1:
        return round(xs[0], 3)
    pos = (len(xs) - 1) * float(q)
    lo, hi = int(pos // 1), int(-(-pos // 1))
    if lo == hi:
        return round(xs[lo], 3)
    return round(xs[lo] + (xs[hi] - xs[lo]) * (pos - lo), 3)


def _pacing_median(values):
    return _pacing_pct(values, 0.5)


def _draft_stats(content: dict) -> dict:
    """成片侧的可比量（全部读**落盘 JSON**，与 `json_pacing` / `json_beat_sync` 同口径）。

    ⚠️ 段数/段均与 `_pacing_stats()` **同一个函数**（⛔ 不另立第二套），多视频轨的段都算。
    """
    s = _pacing_stats(content)
    durs, starts = [], []
    for _name, track in _iter_tracks(content):
        if (track or {}).get("type") != "video":
            continue
        for seg in (track or {}).get("segments") or []:
            tr = (seg or {}).get("target_timerange") or {}
            st, d = tr.get("start"), tr.get("duration")
            if not (isinstance(st, (int, float)) and isinstance(d, (int, float)) and d):
                continue
            durs.append(float(d) / 1e6)
            if float(st) / 1e6 > 0.05:              # ⛔ 0 是必然起点，不算切点（同 json_beat_sync）
                starts.append(round(float(st) / 1e6, 3))
    s["shot_durs"] = sorted(durs)
    s["cut_starts"] = sorted(set(starts))
    return s


def _dev_scale(part: float, whole: float, unit: str) -> str:
    """把「差了多少」写成**可复核**的样子（数值 + 单位 + 占整体的百分比）。

    ⚠️ `whole` 是**占比（0~1 的分数）**，不是"整体的秒数" —— 2026-10-24 **真机跑**（§23.116）抓到的
       用法错误：⑤ 把片长 19.652**秒**当占比传进来 ⇒ 打出「差 3.75s（占 **1965%**）」✗。
       正确用法：`_dev_scale(dev * span, dev, 's')` ⇒「差 3.75s（占 19%）」✓。
    """
    return f"{part:.2f}{unit}（占 {whole * 100:.0f}%）" if whole else f"{part:.2f}{unit}"


def json_sample_deviation(content: dict, sample: dict, facts_materials=None,
                          beats=None, tone_family: str = "") -> "list[str]":
    """⭐ 成片 vs 样片画像的**偏差对比检查**（**建议型**：不进 `ALL_CHECKS`、不影响 rc）。

    至少比这六项（用户口径）：
      ① 节奏-刀速 · ② 段落时长分布 · ③ 转场风格占比 · ④ 切点-节拍对齐率 ·
      ⑤ 记忆点位置 · ⑥ 调性家族
    ⛔ 每条都给**数值 + 一句话**；判偏离的尺度**全部从样片/成片自己推**：
      · 段落区间 = 样片自己的段落分位（p10~p90）
      · 段落**数** = 把样片的 p10~p90 **换算到成片自己的时长**之后的区间（⛔ 不拿「样片刀速 × 成片时长」
        这个点估计判——段数是时长驱动的，成片短一半段数就该少一半 ✓ 2026-10-24 真机踩到过自相矛盾）
      · 转场/对齐 = **事件粒度**（差 1 个事件不算不同风格，差 ≥2 个才算）
      · 记忆点位置 = **成片自己的段落宽**（位置差超过一个段落宽才算挪走了）
      · 调性 = **词面重合**（样片族词 ∩ 成片声明的族词）
    ⛔ 一项都测不到（样片那项不可得 / 成片没声明族…）⇒ **如实说不可比**，⛔ 不硬凑。
    """
    if not sample:
        return []
    rh = sample.get("rhythm") or {}
    trs = sample.get("transitions") or {}
    als = sample.get("beat_alignment") or {}
    mps = sample.get("memory_points") or {}
    tons = sample.get("tone") or {}
    d = _draft_stats(content)
    # ⚠️ 2026-10-24 **真机跑**（§23.116）抓到的第三个毛病：抬头原先写成「样片 {d['sec']}」—— 那是**成片**
    #    的时长 ✗（真机那一轮打出「样片 19.652 / 成片 19.7s」，而样片其实是 29.434s）。样片时长只有
    #    `sample.sample.duration_s` 一个真源；拿到了就报，拿不到就**不报**（⛔ 不拿成片的数顶替）。
    _s_sec = (sample.get("sample") or {}).get("duration_s")
    _s_txt = f"样片 {float(_s_sec):.1f}s / " if isinstance(_s_sec, (int, float)) else ""
    out = [f"sample_deviation 成片 vs 样片「{(sample.get('sample') or {}).get('name')}」的偏差对比"
           f"（**建议型**：不进判据、不影响 rc；{_s_txt}成片 {d['sec']:.1f}s、"
           f"成片 {d['clips']} 段）—— 尺度全部取自样片/成片自身，⛔ 本轮没新拍审美阈值"]

    # ── ① 节奏-刀速 ──────────────────────────────────────────────────────────
    if rh.get("avg_shot_s") and d["avg"]:
        s_avg, t_avg = float(rh["avg_shot_s"]), float(d["avg"])
        band = _pacing_tier_of(t_avg)
        dev = (t_avg - s_avg) / s_avg * 100.0
        lo, hi = rh.get("shot_p10_s"), rh.get("shot_p90_s")
        uniform = (lo is not None and hi is not None
                   and abs(float(hi) - float(lo)) <= SAMPLE_UNIFORM_SPAN_S)
        inside = (lo is not None and hi is not None and lo <= t_avg <= hi)
        if uniform:
            # ⚠️ 2026-11-19 真机：样片 8 刀全是 0.6s ⇒ p10=p90=0.6，旧文案会写
            #    「放宽到 [0.6, 0.6]s」——那不是建议，是把点值当目标，模型据此把 15s
            #    拆成 19 刀。等长样片只能说「偏快/偏慢」，**不能**推算段均或段数。
            out.append(
                f"sample_deviation ① 刀速/段均：样片 {s_avg:.2f}s（{rh.get('band')} 档，"
                f"镜头**近乎等长**：p10~p90 = {lo}~{hi}s 退化成点值）｜成片 {t_avg:.2f}s"
                f"（{band} 档）⇒ 偏差 {dev:+.0f}%；⛔ 等长样片不能当目标——不要求每镜 "
                f"{s_avg:.2f}s，段均只作参考：按内容与素材承载定"
                f"（尺度 = 样片自己的段落分位，⛔ 不是本轮拍的阈值）")
        else:
            out.append(
                f"sample_deviation ① 刀速/段均：样片 {s_avg:.2f}s（{rh.get('band')} 档）｜成片 {t_avg:.2f}s"
                f"（{band} 档）⇒ 偏差 {dev:+.0f}%；样片段落区间 p10~p90 = {lo}~{hi}s ⇒ "
                + ("成片**落在区间内**（同款）" if inside else
                   f"成片**落在区间外**（{'比样片更碎' if dev < 0 else '比样片更慢'}）⇒ 只作参考："
                   f"内容确实需要这个长度就保留；想更接近样片节奏再把平均镜头"
                   f"{'压到' if dev < 0 else '放宽到'} [{lo}, {hi}]s，⛔ 别为同款硬拆/硬拉"
                   f"（尺度 = 样片自己的段落分位，⛔ 不是本轮拍的阈值）"))

    # ── ② 段落时长分布 ───────────────────────────────────────────────────────
    if rh.get("shot_p50_s") and d.get("shot_durs"):
        s_p50 = float(rh["shot_p50_s"])
        t_p50 = _pacing_median(d["shot_durs"])
        t_p10 = _pacing_pct(d["shot_durs"], 0.10)
        t_p90 = _pacing_pct(d["shot_durs"], 0.90)
        _p10, _p90 = rh.get("shot_p10_s"), rh.get("shot_p90_s")
        _uniform = (_p10 is not None and _p90 is not None
                    and abs(float(_p90) - float(_p10)) <= SAMPLE_UNIFORM_SPAN_S)
        if _uniform:
            # ⚠️ 同上：p10=p90 ⇒ 旧实现会算出「同款区间 25.0~25.0 段」并把 19 段判成
            #    「低于样片密度区间」——这是把等长样片的点值当目标，直接推高重复镜头。
            out.append(
                f"sample_deviation ② 段落时长分布：样片 p10/p50/p90 = {_p10}/{s_p50}/{_p90}s"
                f"（{rh.get('shot_count')} 段，镜头**近乎等长**）｜成片 {t_p10}/{t_p50}/{t_p90}s"
                f"（{d['clips']} 段）⇒ 中位偏差 {t_p50 - s_p50:+.2f}s；⛔ 等长样片**不能推算段数**"
                f"（不按「成片时长×刀速」换算，也不把样片段数当目标）⇒ 只作参考："
                f"段数按内容与素材承载定，重复镜头要有明确内容理由")
        else:
            exp_shots = d["sec"] * float(rh.get("cuts_per_second") or 0)
            # ⚠️ 2026-10-24 **真机跑**（§23.116）抓到的自相矛盾：② 原先只拿「成片时长 × 样片刀速」这个
            #    **点估计**判偏离 ⇒ 真机那一轮 ① 说「段均落在样片区间内（同款）」✓ 而 ② 说「偏离，按 3 段排」
            #    ✗ —— 同一条成片拿到两条互相打架的建议。根因：**段数是时长驱动的**，成片比样片短一半，
            #    段数自然少一半，这不叫不同款。⇒ 判据改成**区间**：样片 p10~p90 换算到这条成片的时长上，
            #    允许一个**事件粒度**的余量（与 ① 同一套尺度 ⇒ 两条永远同向）。
            shot_lo = d["sec"] / float(_p90 or 0) if _p90 else None
            shot_hi = d["sec"] / float(_p10 or 0) if _p10 else None
            in_band = (shot_lo is not None and shot_hi is not None
                       and shot_lo - SAMPLE_EVENT_GRAIN <= d["clips"] <= shot_hi + SAMPLE_EVENT_GRAIN)
            out.append(
                f"sample_deviation ② 段落时长分布：样片 p10/p50/p90 = {_p10}/"
                f"{s_p50}/{_p90}s（{rh.get('shot_count')} 段）｜成片 {t_p10}/{t_p50}/"
                f"{t_p90}s（{d['clips']} 段）⇒ 中位偏差 {t_p50 - s_p50:+.2f}s；按样片刀速折算的上限 = 成片 {d['sec']:.1f}s × "
                f"样片 {rh.get('cuts_per_second')} 刀/秒 = {exp_shots:.1f} 段（只作参考，⛔ 不是目标）⇒ 成片 {d['clips']} 段（相差 "
                f"{abs(d['clips'] - exp_shots):.1f} 段 ⇒ "
                + ("**同量级**" if in_band else
                   f"**偏离**（{'段数超过样片密度上限' if d['clips'] > (shot_hi or 0) + SAMPLE_EVENT_GRAIN else '段数低于样片密度区间'}；"
                   f"同款区间 = 成片时长 ÷ 样片段落区间 p10~p90 = "
                   f"{shot_lo:.1f}~{shot_hi:.1f} 段，允许 ±{SAMPLE_EVENT_GRAIN} 个事件粒度）"
                   f" ⇒ 只作参考：内容需要就保留，不需要这么碎就合并、需要更静就少切，"
                   f"⛔ 别为同款硬拆或硬凑")
                + f"；尺度 = 样片自己的段落分位 × 成片自己的时长）")

    # ── ③ 转场风格占比 ───────────────────────────────────────────────────────
    share = trs.get("non_hard_cut_share")
    if share is not None and d["clips"] >= 2:
        exp_ev = float(share) * (d["clips"] - 1)
        got = int(d["transitions"])
        out.append(
            f"sample_deviation ③ 转场风格占比：样片「有转场」{round(float(share) * 100)}%"
            f"（{trs.get('hard_cuts')} 硬切 + {trs.get('real_transitions')} 真转场）｜成片挂转场 "
            f"{got} 个 / {d['clips'] - 1} 个接缝 ⇒ 期望 {exp_ev:.1f} 个 ⇒ 差 {abs(got - exp_ev):.1f} 个事件 ⇒ "
            + ("**同量级**" if abs(got - exp_ev) < SAMPLE_EVENT_GRAIN else
               f"**偏离**（差 ≥{SAMPLE_EVENT_GRAIN} 个事件才算不同风格；"
               f"⛔ 具体转场名不可得 ⇒ 只同款到「硬切/有转场」这一层）"
               f" ⇒ 只作风格参考：按每个接缝的内容关系选；想更接近样片再把转场数调到 ≈{round(exp_ev)} 个，"
               f"⛔ 不为凑比例/种类硬换"
               f"（尺度 = 样片比例 × 成片自己的接缝数）"))

    # ── ④ 切点-节拍对齐率 ────────────────────────────────────────────────────
    tol_ms = BEAT_SYNC_TOLERANCE_US // 1000
    if als.get("rate") is not None and d["cut_starts"]:
        # 与 `json_beat_sync` 同一口径：值可能是列表（旧）或 beats 字典（新，带 `covered_s`）
        # ⇒ 一律 `_onsets_of`；覆盖范围（长素材只解前 120s）之外的切点**不判**（⛔ 没测≠没对上）。
        onsets, covered = [], 0.0
        for _k, xs in (beats or {}).items():
            _xs = _onsets_of(xs)
            if len(_xs) > len(onsets):
                onsets, covered = _xs, _covered_of(xs)
        judged = [t for t in d["cut_starts"] if not (covered and t > covered + 0.05)]
        if len(onsets) >= 2 and judged:
            bad = [t for t in judged if min(abs(t - float(o)) for o in onsets) > tol_ms / 1000.0]
            t_rate = 1.0 - len(bad) / len(judged)
            exp_bad = (1.0 - float(als["rate"])) * len(judged)
            out.append(
                f"sample_deviation ④ 切点-节拍对齐率：样片 {round(float(als['rate']) * 100)}%"
                f"（{als.get('aligned')}/{als.get('count')} 刀，容差 ±{als.get('tolerance_ms')}ms）｜"
                f"成片 {round(t_rate * 100)}%（{len(judged) - len(bad)}/{len(judged)} 刀，"
                f"同一容差 ±{tol_ms}ms、同一 onset 来源）⇒ 偏差 "
                f"{(t_rate - float(als['rate'])) * 100:+.0f} 个百分点；未对齐刀数 成片 {len(bad)} 刀 vs "
                f"按样片比例算的期望 {exp_bad:.1f} 刀 ⇒ "
                + ("**同量级**" if len(bad) < exp_bad + SAMPLE_EVENT_GRAIN else
                   f"**偏离**（差 ≥{SAMPLE_EVENT_GRAIN} 刀才算不同风格）⇒ 只作参考：内容不需要卡点就不追；"
                   f"想更接近样片再吸 `AJ_BEATS` 的 onset（⛔ 别自己发明网格、别为对齐硬切）")
                + (f"；另有 {len(d['cut_starts']) - len(judged)} 刀在鼓点覆盖范围（前 {covered:g}s）"
                   f"之后 ⇒ 没有 onset 可比 ⇒ 不判" if len(judged) < len(d["cut_starts"]) else ""))
        else:
            out.append("sample_deviation ④ 切点-节拍对齐率：⛔ **不可比**（"
                       + ("成片侧的事实里没有 ≥2 个 onset 可用 ⇒ 没有可比的鼓点网格"
                          if len(onsets) < 2 else
                          "切点全在鼓点覆盖范围之后 ⇒ 没有可判的切点")
                       + "）")
    else:
        out.append("sample_deviation ④ 切点-节拍对齐率：⛔ **不可比**（"
                   + ("样片这一项不可得（无 onset）" if als.get("rate") is None else "成片没有切点")
                   + "）")

    # ── ⑤ 记忆点位置 ─────────────────────────────────────────────────────────
    s_center = mps.get("visual_busiest_center_frac")
    strong = [((a + b) / 2.0) / 1e6 for a, b, hard, _any in json_strong_segments(content) if hard]
    span = d["sec"] or 0.0
    seg_w = (d.get("avg") or 0.0) / span if span else 0.0
    if s_center is not None and strong and span:
        # ⚠️ 2026-10-26 **真机用例**（§23.128）抓到的假偏离 ✗：这里原来是 `sum(strong)/len(strong)`
        #    = **所有强处理段的平均中心** ✗，而样片侧 `visual_busiest_center_frac` 是**单个最密窗口**
        #    的中心 ⇒ 两侧**不是同一类量**：§7.4 允许多处强处理，只要有两处，平均值就**永远落不到
        #    任何一处上** ✗。真机那一轮实测：强处理在 8.3% 与 74.9%，平均 41.6% ⇒ 判「偏离 34 个百分点」
        #    ✗，**而判据自己给的建议「把最强的那一处挪到 76% 附近」其实已经满足** ✓（样片 76% ✓）。
        #    ⇒ 判据改成**离样片最近的那一处**（与样片同类：问的是"有没有一处记忆点在样片那个位置附近"），
        #    平均中心只当明细如实列出 ✓（⛔ 不再用它判 ✗）。
        centers = [x / span for x in strong]
        best = min(centers, key=lambda x: abs(x - float(s_center)))
        dev = abs(best - float(s_center))
        mean_c = sum(centers) / len(centers)
        out.append(
            f"sample_deviation ⑤ 记忆点位置：样片最密窗口中心在片长 {round(float(s_center) * 100)}%"
            f"（音轨高潮 {round(float(mps.get('audio_climax_frac')) * 100)}%"
            f"）｜成片 {len(strong)} 处强处理（中心 "
            + "、".join(f"{round(c * 100)}%" for c in sorted(centers))
            + f"；平均 {round(mean_c * 100)}%）⇒ 离样片最近的那一处差 "
            f"{round(dev * 100)} 个百分点（= {_dev_scale(dev * span, dev, 's')} ⇒ 也就是 "
            f"{dev / max(seg_w, 1e-9):.2f} 个段落宽）⇒ 判偏离的尺度 = "
            f"成片自己的段落宽 {round(seg_w * span, 2)}s ⇒ "
            + ("**位置同款**" if dev <= max(seg_w, 1e-9) else
               "**偏离**（离样片最近的那一处也差出一个段落宽 = 记忆点挪走了）⇒ 想同款就把最强的那一处"
               f"挪到片长 {round(float(s_center) * 100)}% 附近；如果内容高潮本来就在别处，可以不挪，"
               f"（⛔ 记忆点仍要可辨识，但内容/节奏强调也算，⛔ 不必加特效）"))
        cl_hit = _climax_candidates(content, facts_materials)
        if cl_hit:
            when, name, _cs, ratio = max(cl_hit, key=lambda c: c[3])
            out.append(
                f"sample_deviation ⑤b 记忆点位置（音频侧）：样片音轨高潮在 "
                f"{round(float(mps.get('audio_climax_frac')) * 100)}%｜成片音乐「{name}」最响处映射到 "
                f"成片 {when:.1f}s = {round(when / span * 100)}%（峰值是常态的 {ratio:.2f} 倍）⇒ 差 "
                f"{round(abs(when / span - float(mps.get('audio_climax_frac') or 0)) * 100)} 个百分点"
                f"（⛔ 只报位置，不据此判失败）")
    else:
        out.append("sample_deviation ⑤ 记忆点位置：⛔ **不可比**（"
                   + ("样片没有最密窗口" if s_center is None else
                      "成片里没有强处理；记忆点也可能由内容事件/节奏变化承担 ⇒ "
                      "**不据此要求补特效**，更别为消警告加")
                   + "）")

    # ── ⑥ 调性家族 ───────────────────────────────────────────────────────────
    # ⚠️ 2026-10-2x 修（本轮用例 S7 抓到）：原先用一张**手写的**色调词表判断"族词重合"，结果是
    #    两边都说假话 —— ① 声明 `冷调`（**根本不是已知族名**）被判成"族词有重合（同族）"；
    #    ② `电影情绪` / `温暖治愈` 这些**真族名**在自己的词表里一个词都对不上，被判成"调性家族偏离"
    #    （用户明明照 §7.2 抄了族名却收到一条偏离）。
    #    现在只有一条口径：**样片测到的色调词是否出现在该族自己的滤镜名里**
    #    （`TONE_FAMILIES[fam]["filter"]`，例：样片测到「暗调」⊂ 电影情绪的滤镜名「暗调电影」）。
    #    对不上 ⇒ **不可比**（⛔ 不判偏离）：族名是情绪词、样片测的是色温/亮度词，两边**不同源**，
    #    硬比就是编（本项目最恨的"把推算说成实测"）。
    s_words = list(tons.get("words") or [])
    fam = str(tone_family or "").strip()
    fam_filters = [str(n) for n in ((TONE_FAMILIES.get(fam) or {}).get("filter") or [])]
    hit_words = sorted({w for w in s_words if any(w in n for n in fam_filters)})
    if s_words and fam:
        verdict = (
            f"**族词有重合**（{'、'.join(hit_words)} 出现在该族 {len(fam_filters)} 个滤镜名里 ⇒ 同族）"
            if hit_words else
            "**不可比**（样片的色调词在这族的滤镜名里**一个都对不上**：族名是情绪词、样片测的是"
            "色温/亮度词，两边不同源 ⇒ ⛔ 不据此判偏离；要同款就按 §7.2 为这一族挑滤镜，"
            "并在汇报里说清挑了哪个）")
        if fam not in TONE_FAMILIES:
            verdict = (f"**不可比**（`{fam}` 不是已知族名 ⇒ 先照 §7.2 抄 "
                       f"{' / '.join(TONE_FAMILIES)} 之一；⛔ 不按自造的名字判偏离）")
        out.append(
            f"sample_deviation ⑥ 调性家族：样片「{tons.get('main')}」"
            f"（色调词 {'、'.join(s_words)}）｜成片脚本声明 `TONE_FAMILY` = {fam} ⇒ " + verdict
            + "；⛔ 成片**像素**调性不可得（没渲染过）⇒ 只能比「声明的族名 vs 该族自己的滤镜名」")
    else:
        out.append("sample_deviation ⑥ 调性家族：⛔ **不可比**（"
                   + ("样片调性没测出来" if not s_words else
                      "成片脚本没声明 `TONE_FAMILY` ⇒ 想要这一项同款就在脚本顶部写上它")
                   + "）")
    # ── ⑦ 字幕节奏（⭐ §23.154 L3）───────────────────────────────────────────────
    # ⛔ 只在**样片被识别过**时才有这一项；⛔ 无字幕轨不判偏离（有人就是不要字幕）。
    _cad = subtitle_cadence_note(content, sample.get("speech"))
    if _cad:
        out.append(f"sample_deviation ⑦ 字幕节奏：{_cad}")
    return out


# ⭐ §23.116：**"有没有真的报偏离"** 的判据 —— 执行器据此决定要不要把 6~7 行逐条明细全打出来
#   （一条都不偏离时只打摘要那一行：每多一行都要在之后每一步重发，见 SKILL 铁律 ⑧~⑫）。
#   ⛔ 这不是第二套判定：**判偏离的规则只有 `json_sample_deviation` 一处**，这里只认它写在
#      输出里的**判词**（下面两个词与它一一对应）；⛔ 措辞一改，回归 `S7_样片偏差要报` 立刻红
#      （＝防止"过滤逻辑"与"判定措辞"悄悄漂开）。
# ⚠️ 必须连**粗体星号**一起认（2026-10-2x 实测踩到）：⑥ 里写着「⛔ 不据此判偏离」「⛔ 不按自造的
#    名字判偏离」—— 这两句**是否定句**，只认裸词「偏离」会把一串"没偏离"的明细全打出来
#    （回归 S9 抓到：同款的一轮把 6 行全刷了）。判词一律写成 `**偏离**` / `**落在区间外**`。
SAMPLE_DEV_MARKERS = ("**偏离**", "**落在区间外**")


def sample_deviation_flagged(lines) -> bool:
    """这批 `sample_deviation` 行里有没有**真报了偏离**（摘要那行不算：它只写"偏差对比"）。"""
    return any(any(m in str(ln) for m in SAMPLE_DEV_MARKERS) for ln in (lines or [])[1:])


# ══ ⭐ §23.205：样片转场是**组合项**（种类/第一刀/最后一刀/连发）的偏差检查（建议型）════════
#   为什么必须有这一条：§23.116 的 ③ 只比**占比** ⇒ 「一种转场贯穿全文、没有开场转场」在
#   占比口径下是"合规"的 ✗（2026-11-03 用户真机缺陷：成片"就用一个转场贯穿全文，也没有
#   开场特效"）。⛔ 同一条纪律：不进 `ALL_CHECKS`、不影响 rc；尺度全部取自样片/成片自身。
SAMPLE_BURST_GAP_S = 0.3   # 连发口径：相邻换镜间隔 < 0.3s 算连发
                           # ⚠️ 与 `aj_probe.CLUSTER_GAP_S` **同一个常量**（⛔ 不能 import aj_probe：成环；
                           #   与 SAMPLE_EXT 同一份名单那条是同一个理由）—— 改一处必须改另一处


def _draft_transitions(content: dict) -> "list[dict]":
    """落盘 JSON 里**每个真挂上的转场**：名字 + 挂在哪个接缝 + 时长（纯函数，可单测）。

    形状（库源码实测）：转场素材在 `materials.transitions`（`{id,name,duration(µs)}`）；
    转场挂在**前一个片段**的 `extra_material_refs` 上 ⇒ 接缝时刻 = 该片段的终点
    （`target_timerange.start + duration`）。⛔ 挂在末片段上的转场剪映**不播**（库不拦）⇒
    它只会出现在**片尾之后**、落不进任何真实接缝 ⇒ 开场/结尾判定天然不认它。
    """
    mats = (content or {}).get("materials") or {}
    by_id = {}
    for m in (mats.get("transitions") or []):
        if isinstance(m, dict) and m.get("id"):
            by_id[str(m["id"])] = m
    out = []
    for _name, track in _iter_tracks(content):
        if (track or {}).get("type") != "video":
            continue
        for seg in (track or {}).get("segments") or []:
            tr = (seg or {}).get("target_timerange") or {}
            st, du = tr.get("start"), tr.get("duration")
            if not (isinstance(st, (int, float)) and isinstance(du, (int, float))):
                continue
            for ref in (seg or {}).get("extra_material_refs") or []:
                m = by_id.get(ref)
                if not m:
                    continue
                out.append({"name": str(m.get("name") or "?"),
                            "at_s": round((float(st) + float(du)) / 1e6, 3),
                            "duration_s": round(float(m.get("duration") or 0) / 1e6, 3)})
    out.sort(key=lambda t: t["at_s"])
    return out


def sample_transition_combo(content: dict, sample: dict) -> "list[str]":
    """⭐ §23.205：成片 vs 样片画像的**转场组合**偏差对比（**建议型**：不进 `ALL_CHECKS`、不影响 rc）。

    比四项（全部有数才说）：① 转场**种类**数 ② 第一刀挂不挂转场 ③ 最后一刀挂不挂转场
    ④ 连发对数（相邻换镜间隔 < `SAMPLE_BURST_GAP_S`）—— 两侧时长都有时按**比例**折算
       （next49：绝对数跨时长不可比，91s/11 处不能要求 20s 也 11 处），缺时长回退旧绝对数。
    ⛔ 只报**偏离**，且只报"成片**少于/缺**样片"的方向（样片没有而成片多加 = 创造性，⛔ 不判；
       唯一例外是第一刀/最后一刀：样片是硬切而成片挂了转场 ⇒ 同款要的是直接切，如实说一句）。
    ⛔ 一样不偏 ⇒ 一个字不说（与 `sample_deviation_flagged` 的省上下文纪律同源）。
    ⛔ 尺度全部取自样片/成片自身：种类数 = 样片可分辨的去重类别（最多 3 种）；第一刀/最后一刀 =
       样片第一次/最后一次真换镜的类别；连发间隔 = 与样片侧 `CLUSTER_GAP_S` 同一个常量。
    ⛔ 具体转场名/几刷/布局/开场动画不可得 ⇒ 只同款到「种类数/第一刀/最后一刀/连发对数」这一层。
    """
    if not sample:
        return []
    trs = sample.get("transitions") or {}
    if not (trs.get("effect_kind_count") or trs.get("burst_pairs")
            or trs.get("opening_is_transition") is not None
            or trs.get("ending_is_transition") is not None):
        return []                                 # 旧画像（没组合项字段）⇒ 一个字不说
    d = _draft_stats(content)
    cuts = d.get("cut_starts") or []
    trs_draft = _draft_transitions(content)
    names = sorted({t["name"] for t in trs_draft})
    out = []

    def _covers(t, boundary_s):
        return abs(t["at_s"] - boundary_s) <= max(t["duration_s"], 0.05) + 0.05

    # ── ① 种类：样片 ≥2 种而 成片 < 样片种数 ⇒ 报（"一种转场贯穿全文"正是用户缺陷）────
    kinds = int(trs.get("effect_kind_count") or 0)
    if kinds >= 2 and len(names) < kinds:
        out.append(
            f"sample_combo 转场种类：样片用了 {kinds} 种（{'、'.join(trs.get('effect_kinds') or [])}）"
            f"｜成片只有 {len(names)} 种（{('、'.join(names)) if names else '一种都没挂'}）"
            f"⇒ ⛔ 一种转场贯穿全文 = 手法组合没同款；想同款就给 ≥{kinds} 种**不同名字**的转场"
            f"（⛔ 具体名字不可得 ⇒ 只同款到种类数这一层；建议型，不影响 rc）")

    # ── ② 第一刀 / 最后一刀：镜像样片（两边方向都报 —— 样片是硬切而成片挂了 = 没同款）────
    for _lab, _key, _cls_key in (("第一刀", "opening_is_transition", "opening_cls"),
                                 ("最后一刀", "ending_is_transition", "ending_cls")):
        want = trs.get(_key)
        if want is None or not cuts:
            continue
        b = cuts[0] if _lab == "第一刀" else cuts[-1]
        got = [t for t in trs_draft if _covers(t, b)]
        if want and not got:
            out.append(
                f"sample_combo 开场/结尾：样片{_lab}是「{trs.get(_cls_key)}」（挂转场）｜成片"
                f"{_lab}个接缝（{b:.2f}s）没有转场 ⇒ 想同款就在{_lab}个接缝挂一个（建议型，不影响 rc）")
        elif not want and got:
            out.append(
                f"sample_combo 开场/结尾：样片{_lab}是硬切｜成片{_lab}个接缝（{b:.2f}s）挂了转场"
                f"（{'、'.join(sorted({t['name'] for t in got}))}）⇒ 同款要的是直接切（建议型，不影响 rc）")

    # ── ③ 连发：按**比例**折算期望处数（next49）──────────────────────────────────
    # ⭐ 2026-11-11 真机：样片 91.3s/11 处 vs 成片 20s 被判"只有 0 处 ⇒ 把 11 处靠到 0.3s 内"
    #    ⇒ 绝对数跨时长不可比（20s 按比例只该有 ≈2 处），照做会强行把 10 段剪成 20+ 刀 ✗。
    #    ⇒ 两侧时长都有就用「样片速率 × 成片时长」折算；缺时长才回退旧绝对数口径（行为不变）。
    want_b = int(trs.get("burst_pairs") or 0)
    if want_b and len(cuts) >= 2:
        got_b = sum(1 for a, b in zip(cuts, cuts[1:]) if b - a < SAMPLE_BURST_GAP_S)
        film_s = float(d.get("sec") or 0)
        sample_s = float((sample.get("sample") or {}).get("duration_s") or 0)
        if film_s > 0 and sample_s > 0:
            expect_b = min(float(want_b), want_b * film_s / sample_s)
            cmp_b = max(1, int(round(expect_b)))
            if got_b < cmp_b:
                out.append(
                    f"sample_combo 连发：样片 {sample_s:.1f}s 有 {want_b} 处"
                    f"（{want_b / sample_s:.2f} 处/秒）｜成片 {film_s:.1f}s 只有 {got_b} 处"
                    f" ⇒ 按同款比例≈{cmp_b} 处（相邻真换镜间隔 <{SAMPLE_BURST_GAP_S}s，"
                    f"与样片侧是同一个常量；建议型，不影响 rc）")
        elif got_b < want_b:
            out.append(
                f"sample_combo 连发：样片有 {want_b} 处连发（相邻真换镜时间窗间隔 <{SAMPLE_BURST_GAP_S}s，"
                f"与样片侧是同一个常量）｜成片只有 {got_b} 处 ⇒ 想同款就把 {want_b - got_b} 处"
                f"切点靠到 {SAMPLE_BURST_GAP_S}s 内连发（建议型，不影响 rc）")
    return out


def subtitle_cadence_note(content: dict, sample_speech: "dict | None") -> str:
    """⭐ §23.154（L3）：**字幕节奏**这一项的比法（⑦）—— 样片一条字幕挂多久 vs 成片。

    为什么单列一个函数：`json_sample_deviation`（判偏离）与 `sample_style_requirements`（写要求）
    要用**同一句结论**，两处各写一遍必然漂（这个项目里漂过）。
    ⛔ 只有样片**被识别过**才有这一项（`sample_speech.available`）；否则如实说不可比。
    """
    sp = sample_speech or {}
    if not sp.get("available"):
        return ""
    s_mid, s_max = sp.get("cue_median_s"), sp.get("cue_max_s")
    spans = _subtitle_spans(content)
    head = (f"样片字幕节奏：{sp.get('cue_count')} 条 / 中位 {s_mid}s / 最长 {s_max}s"
            f"（语速 {sp.get('cps')} 字/秒）")
    if not spans:
        return (f"{head}｜成片**没有字幕轨** ⇒ 想同款就挂字幕（`import_srt(srt_path)`）；"
                f"确实不要字幕 ⇒ 这一项不用管")
    t_mid = (spans[len(spans) // 2] if len(spans) % 2 else
             (spans[len(spans) // 2 - 1] + spans[len(spans) // 2]) / 2.0)
    t_max = spans[-1]
    diff = (t_mid - float(s_mid)) / float(s_mid) * 100.0 if s_mid else 0.0
    verdict = ("**同款**（中位差 ≤ 50%）" if abs(diff) <= 50.0 else
               f"⚠️ **偏离** {diff:+.0f}% ⇒ 把每条的时长往 {s_mid}s 靠（尺度 = 样片自己的字幕中位，"
               f"⛔ 不是本轮拍的阈值）")
    return (f"{head}｜成片 {len(spans)} 条 / 中位 {t_mid:.2f}s / 最长 {t_max:.2f}s ⇒ {verdict}")


# 设计文档 8 条里 6 条标「可落代码」；本函数只做**今天事实里已有数据**的 4 条
# （① 暗部多 ② 过曝 ③ 几乎无细节 ④ 自带音乐节奏规整）。
# ⛔ 帧差（静态/高运动）、色调方差、人物/主体都要扩探针 ⇒ 未做（见档案 §23.43）。
#
# ⚠️ 阈值全部来自真机实测（12 个真实素材，2026-10-16）：
#    亮度：纯黑 0.0 / 偏暗 s1 72.5 / 中位 127.2 / 纯白 255.0
#    清晰度：糊片 10.25（1920x1080，亮度正常）vs 正常 150.32、1123.51、2152.36
#    ⇒ **清晰度跨分辨率不可比，组内中位数也不可靠**（5 个 1920x1080 里有 2 个是 0 把中位拖到 10.25）
#      ⇒ 只能用**绝对阈值 + 亮度区间**把「纯色/过曝/欠曝」先排除掉，剩下的才叫"糊"。
MATERIAL_DARK = 70          # 亮度 ≤ 此值算偏暗
MATERIAL_BLOWN = 240        # 亮度 ≥ 此值算过曝
MATERIAL_MIN_DETAIL = 20    # 清晰度低于此值（且亮度正常）算「几乎无细节」
MATERIAL_BEAT_REGULAR = 0.15  # 拍点间隔的相对离散 ≤ 此值算「节奏规整」（实测 music.wav ≈0.00）
# ⚠️ 运动与色调的阈值同样来自上面那批实测（帧差已按抽帧间隔归一化成「每秒变化」）：
#    静止 bright/dark **0.00/s** ｜ long 0.58 ｜ blur 1.67 ｜ loud 2.80 ｜ sharp/vertical ≈2 ｜
#    高运动 s2 **18.90/s**、s1 **65.0/s**
#    色调 R/B：常规素材 0.98~1.00，s1 1.13、s2 **1.42**
MATERIAL_STILL_PER_S = 0.5     # ≤ 此值算「近乎静止」⇒ 建议关键帧推拉
MATERIAL_MOTION_PER_S = 8.0    # ≥ 此值算「高运动」⇒ 适合快切 + 冲击类特效
MATERIAL_COLOR_SPREAD = 1.25   # 同一批素材 R/B 的 max/min ≥ 此值算「色调不统一」


def _path_key(p) -> str:
    return str(p or "").replace("\\", "/").replace("\\\\", "/").strip().lower()


def json_used_materials(content: dict) -> "list[str]":
    """落盘 JSON 里**实际用到**的素材路径（去重，保序）。"""
    out = []
    for key in ("videos", "audios", "texts", "images"):
        for m in (content.get("materials") or {}).get(key) or []:
            k = _path_key((m or {}).get("path"))
            if k and k not in out:
                out.append(k)
    return out


def material_has_text(m) -> bool:
    """画面里已有叠加文字（多为成片/字幕/测试片）—— 同款 B-roll 蒙太奇慎用。

    探针只给「像字的边缘块」，高对比光斑（落日/灯串）会误检；贴片文字的判据是
    **位置固定**：同一位置跨 ≥2 帧，或单帧就 ≥2 块（主标题+副标题）。
    孤零零一帧一个块不算 —— s2.mp4 的太阳高光就是这种（三帧横向 0.64→0.81 漂移）。
    """
    try:
        frames = [r for r in ((m or {}).get("text_regions") or []) if isinstance(r, dict)]
    except (TypeError, ValueError):
        return False
    slots = []
    for r in frames:
        blocks = [b for b in (r.get("blocks") or []) if isinstance(b, dict)]
        try:
            n = int(r.get("count") or len(blocks))
        except (TypeError, ValueError):
            n = len(blocks)
        if n >= 2:
            return True
        for b in blocks:
            try:
                slots.append((round(float(b.get("center_frac") or 0), 2),
                              round(float(b.get("col_frac") or 0), 2)))
            except (TypeError, ValueError):
                continue
    for i, (cr, cc) in enumerate(slots):
        for pr, pc in slots[i + 1:]:
            if abs(cr - pr) <= 0.03 and abs(cc - pc) <= 0.03:
                return True
    return False


def material_has_speech(m) -> bool:
    """素材有人声（口播/对白）—— 无声蒙太奇慎用，口播片才优先。"""
    sp = (m or {}).get("speech")
    if not isinstance(sp, dict):
        return False
    if sp.get("has_speech") is True:
        return True
    try:
        return float(sp.get("speech_s") or 0) > 0
    except (TypeError, ValueError):
        return False


def material_is_dirty(m) -> bool:
    """带叠加文字或人声：不适合被当作“干净补素材”推荐。"""
    return material_has_text(m) or material_has_speech(m)


_SUBJECT_STOP = {"stock", "photo", "video", "clip", "img", "image", "pic",
                 "jpg", "jpeg", "png", "mp4", "mov"}


def material_subject_key(m) -> str:
    """文件名去掉 stock/photo/扩展名后的主题键（work_laptop 视频 vs 图片 ⇒ 同一个）。"""
    name = str((m or {}).get("name") or "").lower()
    stem = name.rsplit(".", 1)[0]
    tokens = [t for t in stem.replace("-", "_").split("_")
              if t and t not in _SUBJECT_STOP and not t.isdigit()]
    return "_".join(tokens)


def material_subject_duplicates(materials) -> "list[list[dict]]":
    """同一主题出现 >1 次（只认**完全相同**的主题键，保守：food ≠ food_veggies）。"""
    groups = {}
    for m in materials or []:
        key = material_subject_key(m)
        if key:
            groups.setdefault(key, []).append(m)
    return [g for g in groups.values() if len(g) > 1]


def json_material_advice(content: dict, facts_materials: "list[dict]") -> "list[str]":
    """§7.3：按**实际用到的素材**给剪辑建议。**只发 warn，不进 problems**（审美/选材建议）。

    设计文档原意：「让 AI 为什么这么剪**有据可依**，而不是随机挑特效」。
    ⇒ 输出必须是**可执行的一句话**（带数字 + 怎么改），不是罗列指标。
    """
    if not facts_materials:
        return []
    by_key, by_name = {}, {}
    for m in facts_materials:
        by_key[_path_key((m or {}).get("path"))] = m
        n = str((m or {}).get("name") or "").lower()
        if n:
            by_name.setdefault(n, m)
    used = []
    for k in json_used_materials(content):
        m = by_key.get(k) or by_name.get(k.rsplit("/", 1)[-1])
        if m and m not in used:
            used.append(m)
    if not used:
        return []
    out = []

    # ①②③ 画面类（只有视频/图片素材有亮度与清晰度）
    # ⚠️ 口径（2026-10-16 试跑发现两处坑）：
    #   探针只对 **video** 抽帧 ⇒ 图片素材 **没有** brightness/sharpness/motion。
    #   ① 图片必须算「画面素材」（它就是天然的静止画面 ⇒ 该建议关键帧推拉）；
    #   ② 但绝不能用 `brightness or 0` 去判它 —— 那会把每张图片都判成「偏暗」。
    pix = [m for m in used if m.get("width")
           and (m.get("brightness") is not None or m.get("kind") == "image")]
    lit = [m for m in pix if m.get("brightness") is not None]
    dark = [m for m in lit if m["brightness"] <= MATERIAL_DARK]
    blown = [m for m in lit if m["brightness"] >= MATERIAL_BLOWN]
    flat = [m for m in lit
            if (m.get("sharpness") is not None and m["sharpness"] < MATERIAL_MIN_DETAIL
                and 30 <= m["brightness"] <= 230)]
    if dark and len(dark) * 2 >= len(lit):
        nm = "、".join(f"{m['name']}({m['brightness']:.0f})" for m in dark[:4])
        out.append(f"material_advice 画面整体偏暗：用到的 {len(lit)} 个可测亮度素材里 {len(dark)} 个亮度 ≤{MATERIAL_DARK}"
                   f"（{nm}）—— 建议整体**提亮**或加暗角营造氛围，**别用高亮/通透类滤镜**（会更黑）")
    if blown:
        nm = "、".join(f"{m['name']}({m['brightness']:.0f})" for m in blown[:4])
        out.append(f"material_advice 有 {len(blown)} 个过曝素材（亮度 ≥{MATERIAL_BLOWN}：{nm}）"
                   f"—— 建议降曝光/压高光，或直接剔除降权（过曝处无法恢复细节）")
    if flat:
        nm = "、".join(f"{m['name']}(清晰度{m['sharpness']:.1f})" for m in flat[:4])
        out.append(f"material_advice 有 {len(flat)} 个画面几乎无细节（亮度正常但清晰度 <{MATERIAL_MIN_DETAIL}：{nm}）"
                   f"—— 疑似糊片/纯色片，建议剔除或排到最后（正常素材清晰度 150+）")

    # ④ 静止 ⇒ 关键帧推拉；⑤ 高运动 ⇒ 快切 + 动态特效（帧差按间隔归一化过才可比）
    # ⚠️ 图片素材**天然静止**（没有帧差）—— 真机八秒竖屏短片用的 still.png 就该建议 Ken Burns，
    #    第一版把它排除在外了（试跑发现）。分母也换成「全部画面素材」。
    mov = [m for m in pix if m.get("motion_per_s") is not None or m.get("kind") == "image"]
    still = [m for m in mov if m.get("kind") == "image"
             or (m.get("motion_per_s") is not None and m["motion_per_s"] <= MATERIAL_STILL_PER_S)]
    # 高运动：**只要用到就提**（第一版要求占 1/3，把「十秒鼓点卡点」挡掉了 —— 它正好用了
    # s1(65/s) 与 s2(18.9/s)，是最该提醒的场景）。这是建议，多提一句不会误导。
    fast = [m for m in mov if m.get("motion_per_s") is not None
            and m["motion_per_s"] >= MATERIAL_MOTION_PER_S]
    fast_dirty = [m for m in fast if material_is_dirty(m)]
    fast_clean = [m for m in fast if m not in fast_dirty]
    if still and len(still) * 2 >= len(mov):
        nm = "、".join(f"{m['name']}({m['motion_per_s']:.2f}/s)" if m.get("motion_per_s") is not None
                       else f"{m['name']}(图片)" for m in still[:4])
        out.append(f"material_advice 用到的画面里 {len(still)}/{len(mov)} 个近乎静止（每秒变化 ≤{MATERIAL_STILL_PER_S}：{nm}）"
                   f"—— 这类素材**自己不会动**，建议用关键帧推拉（渐渐放大 / Ken Burns）制造呼吸感，"
                   f"或靠转场与音乐推进；别指望加特效就能变得有节奏")
    if fast_clean:
        nm = "、".join(f"{m['name']}({m['motion_per_s']:.1f}/s)" for m in fast_clean[:4])
        out.append(f"material_advice 有 {len(fast_clean)} 个高运动干净素材（每秒变化 ≥{MATERIAL_MOTION_PER_S}：{nm}）"
                   f"—— 适合快切 + 冲击类特效/滑动缩放类转场；**放进慢档会显得突兀**（慢档建议 ≤0.8 个变化点/秒）")
    if fast_dirty:
        nm = "、".join(f"{m['name']}({m['motion_per_s']:.1f}/s)" for m in fast_dirty[:4])
        out.append(f"material_advice 有 {len(fast_dirty)} 个高运动素材**疑似带文字/人声**（{nm}）"
                   f"—— 同款蒙太奇/无口播片**慎用**，先看关键帧确认；确实干净就按画面内容用，"
                   f"⛔ 不要因为清晰度高就选成片/测试片")

    # 同一主题重复（work_laptop 视频 + work_laptop 图）：文件名不同但观众看到的是同一个镜头
    dup = material_subject_duplicates(used)
    if dup:
        parts = []
        for g in dup[:3]:
            parts.append(f"{material_subject_key(g[0])}："
                         + "、".join(str(m.get("name") or "?") for m in g))
        out.append(f"material_advice 用到的画面里有**同一主题多次出现**（{'；'.join(parts)}）"
                   f"—— 快切里同一主题只留 1 个画面（视频与图片同主题也算），否则会有重复感")

    # ⑥ 色调不统一 ⇒ 统一调色/同一滤镜（用 R/B 比值的离散度，比绝对 RGB 稳）
    rb = []
    for m in lit:
        cc = m.get("color")
        if cc and len(cc) == 3 and cc[2]:
            rb.append((cc[0] / cc[2], m["name"]))
    if len(rb) >= 2:
        lo, hi = min(rb), max(rb)
        if lo[0] > 0 and hi[0] / lo[0] >= MATERIAL_COLOR_SPREAD:
            out.append(f"material_advice 用到的素材**色调不统一**（R/B 从 {lo[0]:.2f}（{lo[1]}）"
                       f"跨到 {hi[0]:.2f}（{hi[1]}），差 {hi[0] / lo[0]:.2f} 倍）"
                       f"—— 建议统一调色，或给全部素材套**同一个滤镜/同一组调色参数**，否则拼在一起会忽冷忽暖")

    # ⑦ 音乐轨节奏规整 ⇒ 可做卡点（⚠️ 只认 kind=audio：视频自带音轨的 onset 噪声大，
    #    实测 loud.mp4 算出 5.58 拍/秒，那是检测噪声，不是节奏）
    for m in used:
        if (m or {}).get("kind") != "audio":
            continue
        bt = m.get("beats") or {}
        ons = [x for x in (bt.get("onsets") or []) if isinstance(x, (int, float))]
        if len(ons) < 4:
            continue
        gaps = sorted(b - a for a, b in zip(ons, ons[1:]) if b > a)
        if not gaps:
            continue
        med = gaps[len(gaps) // 2]
        spread = (max(gaps) - min(gaps)) / med if med else 9.9
        if med and spread <= MATERIAL_BEAT_REGULAR:
            out.append(f"material_advice 音乐「{m.get('name')}」节奏规整（约 {1 / med:.2f} 拍/秒，"
                       f"间隔波动 {spread * 100:.0f}%）—— **若**本次要做卡点混剪，切点直接用 AJ_BEATS 里的拍点"
                       f"（别自己估）；本次不是卡点片就忽略这句")

    # ⑧ ⭐ 2026-11-05（无样片创造性立项 杠杆③）：**手法菜单** —— 按用到的画面素材**构成**给一条
    #    结构建议（⛔ 最多 1 条防刷屏 ✓ 建议型 ✓ 不影响 rc ✓）。菜单只做"骨架怎么排"，
    #    ⛔ 不进红线手法（闪白/抖动/震动/放大镜/爆闪 ✗）；配方全文见 references/recipes.md。
    if mov:
        if still and len(still) * 2 >= len(mov):
            menu = ("静图为主 ⇒ 可用「编排式运动」骨架：静图关键帧推拉（渐渐放大/Ken Burns）铺底 ＋ "
                    "文字/字幕推进 ＋ 段落叠化 0.5s；节奏靠 BGM 与转场带，⛔ 别靠堆特效撑场")
        elif fast and len(fast) * 2 > len(mov):
            menu = ("高运动素材为主 ⇒ 可用「快切升速」骨架：硬切连发踩拍 ＋ 滑动类转场 ＋ "
                    "高光段给 1 处放大动效当记忆点；⛔ 别整段塞慢镜（高运动进慢档显突兀）")
        elif still and fast:
            menu = ("静图＋高运动混合 ⇒ 可用「动静对比」骨架：静段编排式推拉铺底 → 动段快切升速到高潮"
                    "（对比本身就是节奏）")
        else:
            menu = ""
        if menu:
            out.append(f"material_advice 手法菜单（按素材构成给骨架，⛔ 当参考不当规则 ✗ 配方全文见 "
                       f"references/recipes.md）：{menu}")
    return out


# ── D：时间账 —— 画面必须完整覆盖 [0, 成片长度]，否则那段就是黑帧 ──────────────
#
# 2026-10-15 真机出现**三次**，全是一族：
#   ① L3 卡点：首段 0.00s+1.00s、第二段却从实测鼓点 1.97s 开始 ⇒ **中间 0.97s 黑场**
#   ② 「音乐节拍卡点短片」：视频轨只到 8.50s 而音乐 10.00s ⇒ **片尾 1.50s 黑尾**
#   ③ 重装后那轮：第一段起点写成第一个鼓点 0.97s（不是 0）⇒ **片头 0.97s 黑场**
# 三次都只有"读 JSON 对照时间"才看得出来（模型的交付说明里写的是"10 秒卡点"）。
# ⛔ 前两版只比"片尾"，第 ③ 次就漏了 ⇒ 现在改成**完整覆盖**判据（并集 + 找洞）。
# 这条必须放在**执行器**里：事后验收只能告诉我，拦不住它 —— 放进执行器它才会自己修。
TAIL_GAP_TOLERANCE_US = 500_000      # 0.5s 以内不算（转场/取整的正常误差）


def json_tail_gap(content: dict, allow: bool = False) -> "list[str]":
    """画面必须覆盖 `[0, 成片长度]`：片头 / 中间 / 片尾任何一段没有画面 = 黑帧。

    判据用**所有视频轨的并集**（画中画/全屏叠加也算画面）⇒ 叠加填住的洞不算洞，避免误报。
    确实要"留白"的，在脚本里写 `allow_tail_gap = True` 即可豁免。
    """
    if allow:
        return []
    spans: "list[tuple[int, int]]" = []
    draft_end = 0
    # ⛔ `_iter_tracks` 给的 name 是**轨道中文名**（"主轨道"/"音乐"），不是类型 ——
    #    第一版拿 name == "video" 去比，永远不成立，检查等于没写（执行器日志却显示 status=ok）。
    #    类型必须读 track["type"]（video / audio / text / sticker…）。
    for _name, track in _iter_tracks(content):
        kind = (track or {}).get("type")
        for segment in (track or {}).get("segments") or []:
            span = (segment or {}).get("target_timerange") or {}
            if not isinstance(span, dict):
                continue
            start = int(span.get("start", 0) or 0)
            end = start + int(span.get("duration", 0) or 0)
            draft_end = max(draft_end, end)
            if kind == "video":
                spans.append((start, end))
    if not spans or draft_end <= 0:            # 完全没有视频（纯音频草稿）⇒ 不误报
        return []
    spans.sort()
    holes: "list[tuple[int, int]]" = []
    cursor = 0
    for start, end in spans:
        if start > cursor + TAIL_GAP_TOLERANCE_US:
            holes.append((cursor, start))
        cursor = max(cursor, end)
    if draft_end > cursor + TAIL_GAP_TOLERANCE_US:
        holes.append((cursor, draft_end))
    if not holes:
        return []
    start, stop = holes[0]                     # 只报第一个洞：模型改一处就够了
    # ⛔ 2026-10-18 12:25 真机：脚本产出**整条 5 秒黑帧**（一个画面都没挂上），但老文案把它报成
    #    `tail_gap=5.00s（片尾 0.00s→5.00s …）` ⇒ 模型以为是"片尾留白"，来回改了 8 轮才摸到真因。
    #    洞如果**覆盖全片**，病灶是"压根没挂画面"，必须直接这么说。
    whole = start <= 0 and stop >= draft_end
    where = "全片" if whole else ("片头" if start <= 0 else ("片尾" if stop >= draft_end else "中间"))
    label = {"全片": "black_draft=", "片头": "head_gap=", "片尾": "tail_gap="}.get(where, "gap=")
    fix = {"全片": "**整条片子一个画面都没挂上**（成片只有声音/文字，画面全是黑）⇒ 先确认脚本真的执行到了 "
                   "`draft.add_segment(seg, \"主轨道\")`（素材路径写错、素材列表为空、或循环在中途抛异常都会这样）",
           "片头": "把第一段起点写成 0（别把第一个鼓点当起点），或把第一段往前拉；"
                   "淡入请用动画/转场，别靠留黑",
           "片尾": "补画面到成片长度，或把音频裁到画面结束",
           "中间": "把前后两段接上（中间别留空档；转场不占时间轴，靠留空做不出转场）"}[where]
    return [f"{label}{(stop - start) / 1_000_000:.2f}s（{where} {start / 1_000_000:.2f}s→"
            f"{stop / 1_000_000:.2f}s 没有任何画面 ⇒ 这段是黑帧；成片长 "
            f"{draft_end / 1_000_000:.2f}s）。修法：{fix}；确实要留白就在脚本里写 "
            f"allow_tail_gap = True"
            + (f"（另有 {len(holes) - 1} 处空洞，一并检查）" if len(holes) > 1 else "")]


# ── E：卡点对齐 —— 自称"按鼓点切"就必须真的落在鼓点上 ───────────────────────
#
# 2026-10-15 真机（15:59 十秒卡点短片）：脚本**引用了 AJ_BEATS**、自己也打印出
# `0.975s + n×0.9985s (19 beats)`，但中段六连拍用了 **0.6s 整数字** ⇒ 2.5/3.5/5.5/7.5 正好落在
# 鼓点**中间**（偏 ~490ms），4.3 偏 669ms；只有第一刀真在鼓点上（偏 1ms）。
# 模型的交付说明却写"节奏完全按 music.wav 的鼓点切" —— **名不符实**，只有读 JSON 才看得出来。
#
# ⛔ 只在脚本**确实引用了 `AJ_BEATS`** 时才检查（= 它自称在做卡点）：
#    普通拼接/其它需求的切点本来就与鼓点无关，一律检查会造成大面积误报。
BEAT_SYNC_TOLERANCE_US = 150_000     # 150ms：实测"卡上了"的 ≤110ms、"没卡上"的 ≥270ms
BEAT_SYNC_MAX_BAD = 3                # 允许偶尔几刀不卡（转场/留白是合理设计）


def json_beat_sync(content: dict, beats: dict, allow: bool = False) -> "list[str]":
    """切点是否落在**真实 onset** 上（onset 来自 `AJ_BEATS`，不是"周期×整数倍"猜的）。

    `beats` 形如 `{素材名: [onset 秒, ...]}`。取所有素材 onset 的并集做网格。
    """
    if allow:
        return []
    # ⛔ 网格必须用**鼓点最密的那条素材**（= 音乐/BGM）：实测 `loud.mp4` 自己也有 6 个零散 onset，
    #    取并集会把"0.5s"这种明显没卡上的切点判成"离 loud 的 0.42s 只差 80ms" ⇒ 检查被冲淡。
    #    ⚠️ 表里两种形状都吃：`{名: [秒…]}`（旧）与 `{名: beats 字典}`（新，带 `covered_s`）⇒
    #    一律走 `_onsets_of`；⛔ 别对字典用 `len()`（那是**键数**，不是拍点数 ✗）。
    name, best, covered, meta = "", [], 0.0, {}
    for key, value in (beats or {}).items():
        xs = _onsets_of(value)
        if xs and len(xs) > len(best):
            name, best, covered = key, xs, _covered_of(value)
            meta = value if isinstance(value, dict) else {}
    onsets = sorted({round(float(x), 4) for x in (best or [])})
    if len(onsets) < 2:
        return []                                   # 调用方没给出鼓点 ⇒ 不检查（不能凭空要求）
    starts = []
    for _name, track in _iter_tracks(content):
        if (track or {}).get("type") != "video":
            continue
        for segment in (track or {}).get("segments") or []:
            span = (segment or {}).get("target_timerange") or {}
            if not isinstance(span, dict):
                continue
            start = int(span.get("start", 0) or 0) / 1_000_000
            if start > 0.05:                        # 0 是必然起点，不算"切点"
                starts.append(round(start, 3))
    if not starts:
        return []
    # ⭐ §23.146（第三轮核查 §7.3 第 2 条）：**半拍也算拍** ✓ ——
    #    真机里模型先按"半拍网格"设计（拍与拍中间也切一刀 ✓ 这是卡点片的常见手法 ✓），
    #    而旧判据只认 onset 本体 ⇒ 判它"非鼓点" ⇒ 它被迫改回"一拍一刀"，**丢掉它想要的更紧节奏** ✗，
    #    还多跑了 1 轮 ✓。⇒ 网格 = `onsets ∪ {onset + 周期/2}` ✓（周期用既有 `beat_period` ✓，
    #    ⛔ 不新造数字 ✗）。⚠️ 这条比 `draft_profile.beat_align` **宽**（那边是裸 onset 的"贴合度"
    #    ⇒ 同一份草稿 quality 率可能低于这里的判定 ⇒ 两个读数不一致**不是矛盾**）。
    grid = _beat_grid(onsets)
    bad = []
    skipped = 0
    for start in sorted(set(starts)):
        # ⭐ L1 欠账：覆盖范围（`beats.covered_s`，长素材只解前 120s）**之外**的切点
        #    一个 onset 都没有 ⇒ 判不了"卡没卡上" ⇒ **不判**（⛔ 别把"没测"说成"没对上" ✗）。
        if covered and start > covered + 0.05:
            skipped += 1
            continue
        near = min(abs(start - o) for o in grid)
        if near > BEAT_SYNC_TOLERANCE_US / 1_000_000:
            bad.append((start, near))
    if len(bad) < BEAT_SYNC_MAX_BAD:
        return []
    worst = sorted(bad, key=lambda x: -x[1])[:5]
    # ⭐ §23.128（F13，2026-10-26 真机用例 6/7）：**把"最近的那个鼓点"连同节拍网格一起算给它** ✓。
    #    原来只说"切点直接用 onset 数值" ⇒ 相位要它自己在那串数里摸 ✓；用例 6/7 里它把自己
    #    **刚打印过**的「onsets exactly 1.0s apart」推翻 ✗，自造了一个"1.2 秒网格"的理论 ⇒
    #    周期与相位**都错** ⇒ 6/9 个切点超 150ms（最差 456ms）✗，而汇报里还说"卡在鼓点网格上" ✗。
    #    这一行把**首个 onset（= 相位）与间隔（= 周期）**直接摆出来 ⇒ 不需要它推 ✓（零 token ✓）。
    def _nearest(o):
        return min(onsets, key=lambda x: abs(x - o))
    # ⭐ 2026-11-02 真机：本机缓存歌也已注入进 `AJ_BEATS`（键 `本机缓存BGM(文件名)`，值已是秒 ✓）
    #    ⇒ 两种来源的修法指向同一处（⛔ 别让模型去 `local_bgm` 里自己除 1000 ✗）。
    try:
        _loop_s = float(meta.get("loop_s") or 0)
        _src_n = int(meta.get("tiled_from") or 0)
    except (TypeError, ValueError):
        _loop_s, _src_n = 0.0, 0
    _loop_note = (f"；{_src_n} 个 onset / {_loop_s:g}s 素材循环铺的 ⇒ "
                  f"每 {_loop_s:g}s 从**第一个 onset** 重新开始 ✓") if (_loop_s and _src_n) else ""
    return [f"beat_sync={len(bad)}/{len(set(starts))} 个切点离最近鼓点（`{name}` 的 {len(onsets)} 个 onset，"
            f"{beat_grid_desc(onsets)}{_loop_note}）"
            f"超过 {BEAT_SYNC_TOLERANCE_US // 1000}ms（最差 "
            + "、".join(f"{s:.3f}s 偏 {n * 1000:.0f}ms（最近鼓点 {_nearest(s):.2f}s）" for s, n in worst)
            + (f"；另有 {skipped} 个切点在鼓点覆盖范围（前 {covered:g}s）之后 ⇒ 没有 onset 可比 ⇒ 不判"
               if skipped else "")
            + f"）。若你本来就想按鼓点剪，可拿这组网格核对（首个 onset = 相位，间隔 = 周期）；"
            f"切点另有节奏设计就忽略这条提示（⛔ 它不判失败；不想再看到可写 allow_beat_sync = True）"]


# ── ⭐ §23.153 语音相关的两条 advisory（**只 warn**：不进 `ALL_CHECKS`、不影响 rc）──────────
# 为什么是 advisory 而不是 FAIL：口播切点/"字幕该多长"是**审美与意图**（用户可能就是要打断句、
# 就是要一句字幕挂久一点）⇒ 判 FAIL 只会逼模型白跑一轮；这两条的价值在于**把偏差说出来**。

# 判"切在句中"的容差：距最近的字幕段边界 < 这个值 ⇒ 视为"落在停顿上"（≈ 一次呼吸）
SPEECH_PAUSE_TOL_S = 0.12
SUBTITLE_MAX_S = 8.0            # 一条字幕超过这个长度 ⇒ 大概率没切（真实长句实测 20s 长条）
SUBTITLE_MIN_S = 0.30


def _norm_text(s: str) -> str:
    """归一化：去空白与标点，只留内容字（比文案时不该被标点/空格左右）。"""
    return "".join(ch for ch in str(s or "") if ch.isalnum())


def _subtitle_spans(content: dict) -> "list[float]":
    """成片**字幕条**的时长（秒）—— 只读文字轨的 `target_timerange.duration`。"""
    spans = []
    for _name, track in _iter_tracks(content):
        if (track or {}).get("type") != "text":
            continue
        for seg in ((track or {}).get("segments") or []):
            if not isinstance(seg, dict):
                continue
            rng = seg.get("target_timerange") or {}
            if isinstance(rng, dict):
                d = int(rng.get("duration", 0) or 0) / 1_000_000
                if d > 0:
                    spans.append(d)
    return sorted(spans)


def _speech_cues_by_material(facts_materials) -> "dict[str, list[dict]]":
    """`{素材名: cues}` —— 只收**真识别出人声**的素材（`has_speech` 为假的一律不进）。"""
    out = {}
    for m in (facts_materials or []):
        if not isinstance(m, dict):
            continue
        sp = m.get("speech") or {}
        cues = sp.get("cues") or []
        if sp.get("has_speech") and cues:
            out[str(m.get("name") or "")] = [
                {"start_s": float(c.get("start_s") or 0.0),
                 "end_s": float(c.get("end_s") or 0.0),
                 "text": str(c.get("text") or "")}
                for c in cues if isinstance(c, dict)]
    return out


def json_speech_sync(content: dict, facts_materials, allow: bool = False) -> "list[str]":
    """**切点别切半句话**（advisory）：视频片段的**源起点**若落在某句话中间，就点名说一句。

    判据（只用已有事实，⛔ 不新造数字）：
      · 素材有 `speech.cues`（识别出的字幕段）⇒ 相邻两条 cue 之间的空白就是**自然停顿**；
      · 片段的 `source_timerange.start` 若落在 cue 内部、且距该 cue 的两端都 > `SPEECH_PAUSE_TOL_S`
        ⇒ 这一刀切在句中；
      · 只报**最靠前几处**（一次说清，⛔ 不刷屏），并给出可执行修法（切点挪到 cue 边界）。
    ⛔ 没有口播 / 没有 cues / 模型写了 `allow_speech_sync = True` ⇒ 一个字都不说。
    """
    if allow:
        return []
    by_mat = _speech_cues_by_material(facts_materials)
    if not by_mat:
        return []
    # 素材名 → 素材 id（草稿里片段只带 material_id）
    name_by_id = {}
    for item in ((content.get("materials") or {}).get("videos") or []):
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "")
        base = path.replace("\\", "/").rsplit("/", 1)[-1]
        if base:
            name_by_id[str(item.get("id") or "")] = base
    bad = []
    for _name, track in _iter_tracks(content):
        if (track or {}).get("type") != "video":
            continue
        for segment in (track or {}).get("segments") or []:
            if not isinstance(segment, dict):
                continue
            base = name_by_id.get(str(segment.get("material_id") or ""), "")
            cues = by_mat.get(base) or []
            if not cues:
                continue
            src = segment.get("source_timerange") or {}
            if not isinstance(src, dict):
                continue
            at = int(src.get("start", 0) or 0) / 1_000_000
            if at <= 0.05:
                continue                       # 素材自身起点不是"切点"
            for cue in cues:
                if cue["start_s"] + SPEECH_PAUSE_TOL_S < at < cue["end_s"] - SPEECH_PAUSE_TOL_S:
                    bad.append((base, at, cue))
                    break
    if not bad:
        return []
    shown = "、".join(f"`{n}`@{at:.2f}s（那句从 {c['start_s']:.2f}s 到 {c['end_s']:.2f}s）"
                     for n, at, c in bad[:3])
    more = f" 等 {len(bad)} 处" if len(bad) > 3 else ""
    return [f"口播切点切在句子中间：{shown}{more} —— 观众会在半句话上被「剪断」。"
            f"修法：把这几刀挪到**字幕段边界**（`AJ_FACTS[...]['speech']['cues']` 里每条 cue 的 "
            f"`start_s`/`end_s` 就是自然停顿处，距边界 {int(SPEECH_PAUSE_TOL_S * 1000)}ms 以内算落在停顿上）；"
            f"确实要打断句就在脚本里写 allow_speech_sync = True"]


def json_subtitle_sync(content: dict, facts_materials, allow: bool = False) -> "list[str]":
    """**字幕要与识别结果对得上**（advisory）：文案一致性 ＋ 单条时长合理性。

    为什么必须有这条：真机上模型三种错法都出现过 —— ① 自己编一句"更漂亮"的文案；
    ② 把 20s 的长条原样挂上去（一条字幕挂满屏）；③ 只挂了几条，中间整段没字幕。
    判据（宽松，宁可少报）：
      · 文案：每条字幕与"识别池"里最相近的一条做**字集合重合率**（≤1 才算数），
        < 0.6 视为"自己编的"；只有**过半**字幕对不上才报一条（零星同音字不报）；
      · 时长：任一条 > `SUBTITLE_MAX_S` 或 < `SUBTITLE_MIN_S` ⇒ 报一条（这两头都是"没按停顿切"的症状）。
    ⛔ 没有口播 / 没有字幕轨 ⇒ 一个字都不说（"同款必须安静"）。
    """
    if allow:
        return []
    pool = []
    for cues in _speech_cues_by_material(facts_materials).values():
        pool.extend(_norm_text(c["text"]) for c in cues if _norm_text(c["text"]))
    if not pool:
        return []
    segs = []
    for _name, track in _iter_tracks(content):
        if (track or {}).get("type") != "text":
            continue
        segs.extend([s for s in ((track or {}).get("segments") or []) if isinstance(s, dict)])
    if not segs:
        return []
    texts = {}
    for item in ((content.get("materials") or {}).get("texts") or []):
        if isinstance(item, dict):
            # `type` 是剪映自己的文本类型：`subtitle` = 字幕，`text` = 标题/花字。
            # ⛔ 标题不是字幕：有口播素材的夹子里做标题，不能拿“标题≠原话”报字幕错。
            # 缺 `type` 的旧草稿/测试夹具仍按字幕检查（向后兼容）。
            texts[str(item.get("id") or "")] = (str(item.get("content") or ""),
                                                str(item.get("type") or ""))
    out = []
    mine = []
    for seg in segs:
        body, text_type = texts.get(str(seg.get("material_id") or ""), ("", ""))
        if text_type.lower() == "text":
            continue
        m = re.search(r'"text"\s*:\s*"([^"]*)"', body)
        raw = m.group(1) if m else body
        norm = _norm_text(raw)
        if norm:
            mine.append(norm)
    if mine:
        bad = []
        for norm in mine:
            best = 0.0
            for ref in pool:
                if not norm or not ref:
                    continue
                hit = len(set(norm) & set(ref)) / max(len(set(norm)), 1)
                best = max(best, hit)
            if best < 0.6:
                bad.append(norm)
        if bad and len(bad) * 2 >= len(mine):
            out.append(f"字幕文案与识别结果对不上：{len(bad)}/{len(mine)} 条找不到对应原话"
                       f"（例：{bad[0][:12]}）—— 字幕要用识别出的原话"
                       f"（`AJ_FACTS[...]['speech']['cues']` 或直接 `import_srt(srt_path)`），"
                       f"⛔ 不要自己编；确实要改写就在脚本里写 allow_subtitle_sync = True，"
                       f"并在收尾说明「文案经过改写」")
    span = []
    for seg in segs:
        _body, text_type = texts.get(str(seg.get("material_id") or ""), ("", ""))
        if text_type.lower() == "text":
            # 标题/花字本来就可以挂很久：时长的两条判据只针对字幕
            continue
        rng = seg.get("target_timerange") or {}
        if isinstance(rng, dict):
            span.append(int(rng.get("duration", 0) or 0) / 1_000_000)
    if span:
        too_long = [s for s in span if s > SUBTITLE_MAX_S]
        too_short = [s for s in span if s < SUBTITLE_MIN_S]
        if too_long:
            out.append(f"有 {len(too_long)} 条字幕挂得过久（最长 {max(too_long):.1f}s，建议 ≤ "
                       f"{SUBTITLE_MAX_S:.0f}s）—— 多半是把识别器的**长段**原样挂上去了；"
                       f"用已切分好的 `srt_path`（每条 1–6s）或按 `cues` 自己排")
        elif too_short:
            out.append(f"有 {len(too_short)} 条字幕出现时间过短（最短 {min(too_short):.2f}s）"
                       f"—— 观众看不清；合并相邻短句或把起点对齐到 cue 起点")
    return out


def _onsets_of(value) -> "list[float]":
    """把"一串 onset"的**任意一种来历**摊平成秒列表 ✓。

    ⭐ 两种形状都要吃 ✓：事实里 `beats` 是 `{"onsets": [...], "climax_s": …}` ✓（`aj_probe` 的产物 ✓），
    而 `aj_run._bgm_beats()` 已经把它转成 `{文件名: [秒…]}` ✓ ⇒ 同一个函数两边都得能用 ✓。
    """
    xs = value
    if isinstance(xs, dict):
        xs = xs.get("onsets")
    if not isinstance(xs, (list, tuple)):
        return []
    return sorted(float(x) for x in xs if isinstance(x, (int, float)))


def _covered_of(value) -> float:
    """这一串 onset **覆盖到第几秒** ✓（事实里的 `beats.covered_s`；没有 ⇒ **0.0**）。

    ⭐ L1 欠账：`probe_beats` 只解前 `BEAT_MAX_SECONDS`（120s）⇒ 长素材（实测 187.5s）
       后面的 onset **根本不存在** ✗。若拿"覆盖外"的切点去比网格，必然判成"没卡上" ✗
       ⇒ 判据必须知道边界，⛔ 不能把"没测"说成"没对上"（本项目招牌失败模式）。
    """
    if isinstance(value, dict):
        try:
            return float(value.get("covered_s") or 0)
        except (TypeError, ValueError):
            return 0.0
    return 0.0


def beat_period(onsets) -> float:
    """一串 onset 的**间隔**（秒 ✓）。取**中位数** ⇒ 头尾常有半拍/漏拍 ✓，均值会被拖偏 ✗。

    ⛔ 少于 2 个 onset ⇒ 返回 **0.0**（表示"算不出来" ✓，⛔ 不许编一个 ✗）。
    """
    xs = _onsets_of(onsets)
    if len(xs) < 2:
        return 0.0
    gaps = sorted(round(xs[i + 1] - xs[i], 6) for i in range(len(xs) - 1))
    return gaps[len(gaps) // 2]


def _beat_grid(onsets) -> "list[float]":
    """拍点网格 = **拍 ∪ 半拍**（`onset + 周期/2`）✓ —— `json_beat_sync` 与 `draft_profile`
    共用这一份实现（⛔ 两处各写一遍必漂 ✗）。周期用 `beat_period`；算不出 ⇒ 只给裸 onset。
    """
    grid = sorted({round(float(x), 4) for x in _onsets_of(onsets)})
    period = beat_period(grid)
    if period:
        grid = sorted(set(grid) | {round(o + period / 2, 4) for o in grid})
    return grid


def placed_beat_grid(content, beats, src_dur=0.0, audio_base="") -> dict:
    """按草稿音频轨的**实际摆放**，把 BGM 网格平铺到目标时间（循环/重复片段各算一份）。

    ⭐ next50 真机：`loud.mp4` 只有 5s（28 个 onset），草稿把抽出的 `beat_bgm.wav` 依次
    放 3 段铺满 15s ⇒ 单遍网格把 5s 之后的 13/20 刀判成「偏 3–9s」✗；按每段的
    `目标起点 - 源起点`（含 speed）平移后 20/20 落在 150ms 内（最大偏差 0.032s）✓。
    只认「音频文件名 == audio_base」或「源时长 ≈ src_dur」的段 ⇒ 音效不并进 BGM 网格 ✓。
    没有命中 / 参数不全 ⇒ **原样返回**（⛔ 不猜 ✗）。
    """
    if not isinstance(content, dict) or not isinstance(beats, dict):
        return beats
    xs = _onsets_of(beats)
    if len(xs) < 2:
        return beats
    try:
        src_dur = float(src_dur or 0)
    except (TypeError, ValueError):
        src_dur = 0.0
    base = str(audio_base or "").strip().lower()
    ids = set()
    if base:
        for audio in ((content.get("materials") or {}).get("audios") or []):
            if isinstance(audio, dict) and Path(str(audio.get("path") or "")).name.lower() == base:
                ids.add(str(audio.get("id") or ""))
    src_cover = _covered_of(beats)
    placements = []
    for _name, track in _iter_tracks(content):
        if (track or {}).get("type") != "audio":
            continue
        for segment in (track or {}).get("segments") or []:
            if not isinstance(segment, dict):
                continue
            if ids and str(segment.get("material_id") or "") not in ids:
                continue
            tgt = segment.get("target_timerange") or {}
            src = segment.get("source_timerange") or {}
            try:
                t0 = int(tgt.get("start") or 0) / 1e6
                td = int(tgt.get("duration") or 0) / 1e6
                s0 = int(src.get("start") or 0) / 1e6
                sd = int(src.get("duration") or 0) / 1e6
                sp = float(segment.get("speed") or 1.0)
            except (TypeError, ValueError):
                continue
            if td <= 0 or sd <= 0 or sp <= 0:
                continue
            if not ids and (src_dur <= 0 or abs(sd - src_dur) > max(0.12, src_dur * 0.02)):
                continue
            placements.append((t0, td, s0, sd, sp))
    if not placements:
        return beats
    grid, end = set(), 0.0
    for t0, td, s0, sd, sp in placements:
        lo, hi = s0, s0 + sd
        if src_cover:
            hi = min(hi, src_cover)
        for onset in xs:
            if lo - 1e-6 <= onset <= hi + 1e-6:
                grid.add(round(t0 + (onset - s0) / sp, 4))
        # 覆盖到**有 onset 的那段**为止：长素材只解前 120s 时，120s 之后仍要「不判」
        end = max(end, t0 + max(0.0, hi - s0) / sp)
    if not grid:
        return beats
    out = dict(beats)
    out["onsets"] = sorted(grid)
    out["covered_s"] = round(end, 4)
    out["loop_s"] = round(src_dur, 4)
    out["tiled_from"] = len(xs)
    return out


def beat_grid_desc(onsets) -> str:
    """把一串 onset 讲成**一句话的网格**：首个（相位）+ 间隔（周期）✓。"""
    xs = _onsets_of(onsets)
    if not xs:
        return "没有 onset"
    period = beat_period(xs)
    return (f"首个 {xs[0]:.2f}s、间隔 {period:.2f}s" if period
            else f"只有 {len(xs)} 个 onset（间隔算不出来）")


def beat_grid_line(beats, materials=None) -> str:
    """`[AJ] beats …` 那一行的**值**（零 token 通道 ✓）。没有 BGM ⇒ **""**（⛔ 不打印空行 ✗）。

    ⭐ §23.128（F13）：模型拿到"按鼓点卡点剪"这类需求时**会自己去推**节拍网格 ⇒ 用例 6/7 实测
    它推错（1.2 秒 ✗ 而事实是 1.0 秒 ✓）⇒ 切点全偏 ⇒ 判据报错 ⇒ 它又汇报成功 ✗。把网格**摆到
    它每轮都能看见的行上**，比事后报错便宜得多 ✓。

    ⭐ §23.146（第三轮核查 §7.3 第 3/4 条）：**把"首拍之前的空档"和"末拍到音乐结束的尾巴"
    一并算给它** ✓ —— 真机里这两处各让模型多跑了 1–3 轮（片头 0→0.975s 留黑 ✗、
    BGM 20.000s vs 画面 18.971s 差 1s ✗）。这些数**事实里都有** ✓ ⇒ 零成本提前告知 ⇒ 减轮次 ✓
    （⛔ 不是加规范 ✗）。
    """
    parts = []
    chosen = None
    for name in sorted((beats or {})):
        xs = _onsets_of((beats or {}).get(name))
        if not xs:
            continue
        period = beat_period(xs)
        parts.append(f"file={name} n={len(xs)} 首个={xs[0]:.2f}s"
                     + (f" 间隔={period:.2f}s" if period else ""))
        if chosen is None or len(xs) > len(chosen[1]):
            chosen = (name, xs)
    if chosen and materials:
        dur_s = 0.0
        for m in (materials or []):
            if isinstance(m, dict) and str(m.get("name") or "") == chosen[0]:
                dur_s = int(m.get("duration") or 0) / 1e6
        first, last = float(chosen[1][0]), float(chosen[1][-1])
        if first >= 0.3:
            parts.append(f"首拍 {first:.2f}s ⇒ 0→{first:.2f}s 需要一个**非卡点开场段**"
                         f"（⛔ 别留黑 ✗ —— 它不算「没卡准」，是「还没开始卡」✓）")
        if dur_s and dur_s - last >= 0.3:
            parts.append(f"音乐到 {dur_s:.2f}s，末拍 {last:.2f}s ⇒ 末尾还有 "
                         f"{dur_s - last:.2f}s 要填满（收尾段 ✓ ⛔ 别留黑 ✗）")
    return " ｜ ".join(parts)


# ── C：忘了 save() —— 最危险的静默成功 ───────────────────────────────────────
#
# 2026-10-14 实测复现：脚本调用 create_draft + add_segment 但**从未 save()**，
# runner 依然 rc=0 + `[AJ] check … status=ok` ×2 + `[AJ] result value=ok`，
# 而草稿目录里**只有 `draft_meta_info.json`**（内容 JSON 根本没写）——
# 内存里的草稿对象一切正常，所以内存侧检查全都查不出来。
# 用户打开剪映什么都没有，模型却报"草稿已生成"。
#
# 这条检查必须在**落盘之后**做，所以它需要 folder/name/since 三个上下文，
# 签名与 `ALL_CHECKS` 里的 `fn(draft)` 不同 —— 由 aj_run.py 单独调用。

def check_draft_saved(folder_path, name, since) -> "list[str]":
    """确认这次运行真的把 `draft_content.json` 写进了磁盘。"""
    if not folder_path or not name or name == "?":
        return []                      # 拿不到落点 ⇒ 不误报，交给其它信号
    content = Path(folder_path) / name / "draft_content.json"
    try:
        if not content.is_file():
            return [f"draft_not_saved={content}"]
        if content.stat().st_mtime < since:
            return [f"draft_json_stale={content}"]      # 是旧草稿，本次没写进去
        json.loads(content.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        return [f"draft_json_unreadable={exc}"]
    except Exception as exc:                            # noqa: BLE001
        return [f"draft_json_invalid={exc}"]
    return []


# ══ §5 复杂度判定与分级（2026-10-22 首落地，设计文档 §5）═════════════════════════
#
# 目的（§5.1）：避免「简单需求走重流程」导致的体感缓慢 —— **默认快，只有明确信号才升级**。
#
# ⭐ §5.2 的硬要求：判定信号必须**可计算**，且**跑在调用方**（§4 路径 B）。
#    ⛔ 不能靠模型「感觉」—— 靠感觉就无法校验，也无法提前告知耗时。
#    ⇒ 这一节全是**纯函数**（零 IO、零依赖），三个落点共用同一份实现：
#      · 感知期 `aj_probe.probe()`：算**素材侧**候选档，写进 `AJ_FACTS.grade` + `AGENTS.md` 一行；
#      · 需求期 `aj_rescan.py --grade "<用户原话>"`：算**最终**档、给出告知文案与**读图许可**；
#      · 执行期 `aj_run.py`：同一份输入再算一次（并作为 ③ 输出时长 binding 的同一个数值源）
#        ⇒ 每次运行都打印 `[AJ] grade …`，判定**可复核、可回归**。
#    模型只负责把**用户原话**原样交给调用方（照 `TONE_FAMILY` 的既有声明契约），不参与判定。
#
# 三档（§5.3）：T0 直出（1 个草稿，目标 <20s）· T1 标准（+一句依据，<60s）
#              · T2 深度（+读图，<3min）
# ⚠️ 设计文档 §5.3 还写着 T2「3 个差异化草稿」，但**从未落地**：执行器不检查、提示面不要求
#    （SKILL 行数硬锁 + 未做真机验证，2026-11-02 复核）⇒ 这里不再把它写成现状。
#
# ⭐ **合流点（§5 + V2 看图方案 §4.3）**：**分级器决定「何时允许看图」**（只有 T2 ⇒
#    `allow_read_image=True`）、**感知层决定「看什么图」**（V2 抽的 `keyframes`，
#    高光中心 + 首/中/尾，≤4 张/素材）⇒ 一个机制、**不做两套**：见 `reading_frames()`。
#
# 阈值来源（§5.2 原表标着「🟠 估算，需实测校准」⇒ 2026-10-22 用真实素材实测校准）：
#   实测口径与数字见本节常量注释与档案 §23.99 —— **估算值一个字都没当定论用**。
GRADE_USAGE_WORDS = (
    "抖音", "快手", "小红书", "视频号", "朋友圈", "b站", "哔哩", "平台", "发布", "投放",
    "口播", "解说", "带货", "探店", "预告", "开场", "片头", "封面", "婚礼", "生日", "纪念",
    "宣传", "汇报", "教程", "vlog", "卡点", "快闪",
    # ⭐ §23.126（P8-C）补的三个缺口：原先**一个都没有** ⇒ "团建片 / 安全提醒"这类原话
    #    既判不出用途（⇒ 档位偏保守 ✓ 多花读图预算 ✗）也判不出钩子强度档 ✗。
    "团建", "安全", "提醒",
)
GRADE_STRUCT_WORDS = (
    "拼接", "接起", "连起", "串起", "顺接", "按顺序", "先后", "合并", "叠化", "转场", "卡点",
    "变速", "加速", "放慢", "静音", "去废话", "切掉", "裁掉", "删掉", "加字幕", "字幕",
    "加音乐", "配乐", "加文字", "标题", "排序", "重排", "调整顺序", "压到", "凑到", "剪成",
)
# ⚠️ 模糊词表**必须与调性族词表不相交**（否则同一条需求既「命中族」又「模糊」，规则自相矛盾）：
#    落地前用 `_tone_index()` 逐词核对过 —— 有交集的词一律不进这张表（见档案 §23.99 的核对结果）。
GRADE_VAGUE_WORDS = (
    "酷炫", "炫酷", "好看", "好看点", "高级感", "有感觉", "氛围感", "随便", "看着办",
    "你看着", "惊艳", "大片感", "有质感", "花哨", "热闹点", "酷一点", "美一点",
)
# ⭐ 2026-10-31 真机取证（档案 §23.176）：「12 秒竖屏，暖色调」的签名是
#    `-/-/-/target/-/clips11+/conf3` ⇒ **暖色调没有被算成调性词** ✗。
#    根因：`_tone_index()` 里只有**素材库里的具体名字**（「暖阳冬日」这种），
#    而用户说的是**行业通用形容词** ⇒ 按 §5.3 脚注本该是 T1+ 的审美决策被判成"没有调性"。
#    ⇒ 补一张**保守**的形容词表：只收「说出口就等于做了审美决策」的词，
#    ⛔ 与 `GRADE_VAGUE_WORDS` / `GRADE_STRUCT_WORDS` / `_tone_index()` **逐词不相交**
#    （回归 `L1-CHECK 1` 钉死）—— 模糊词（"氛围感"）不是调性决策，结构词（"字幕"）也不是，
#    族词表里已有的（"胶片"/"怀旧"/"电影感"）不重复收。
GRADE_TONE_ADJECTIVES = (
    "暖色调", "冷色调", "暖调", "冷调", "暖色", "冷色",
    "高饱和", "低饱和", "饱和度", "黑白", "单色",
    "莫兰迪", "赛博", "霓虹",
)
# ⭐ 感知分级升级（2026-11-02 设计 §1/§2 · **只上浮、不下调**）：两张新触发词表 ——
#   `CONTENT_WORDS` = 内容类词：画面里是什么**必须看才知道** ⇒ 强制 allow_read_image=yes（档位不动）；
#   `STRUCT_COMPLEX_WORDS` = 结构复杂度词：要定结构 ⇒ 至少 T1（T0 上浮）。
#   ⛔ 与 VAGUE / STRUCT / TONE 三张表**逐词不相交**（回归 `L1-CHECK` 钉死）；与 USAGE 允许交集
#   （用途轴与内容轴各判各的 ✓，"封面/片头"两轴都吃是**对的** ✓）。
#   ⛔ **不进 `grade_signature`** ✗ —— 历史降级口径（"同类需求做过"）一个字都不动 ✗。
CONTENT_WORDS = (
    "人脸", "人像", "人物", "特写", "产品", "商品", "logo", "商标", "封面",
    "主角", "演员", "嘉宾",
)
STRUCT_COMPLEX_WORDS = (
    "片头", "中段", "片尾", "多段", "叙事", "故事", "章节", "分段",
)
GRADE_ETA_TEXT = {          # ⚠️ 这三句是**实测 wall-clock** 折算的（档案 §23.99 有原始数字）
    "T0": "十几秒",
    "T1": "约 1 分钟",
    "T2": "大约 1–2 分钟",
}
GRADE_HISTORY_MAX = 50      # 调用方历史表上限（只记「需求类型签名」，不记原话）

# ── 校准后的阈值（2026-10-22，真实素材实测；校准前的估算值在档案里对照）────────
# 实测数据源：① `D:\materials` 13 个素材的真实 `AJ_FACTS`（11 视频 / 140.4s）
#            ② 该 11 个视频的**全部 2047 个真实子集**（段数轴上每个 k 都有真实样本）
#            ③ 本机 7 个真实草稿（能对上「用户明说时长」的 4 个）
CLIPS_SIMPLE = 5        # ≤5 段 ⇒ 简单档（§5.2 估算值 5，实测：k=5 的真实子集里 16.5% 判「无冲突」）
CLIPS_COMPLEX = 10      # >10 段 ⇒ 复杂档（§5.2 估算值 10，实测：k≥10 的真实子集 0% 判「无冲突」）
RATIO_SIMPLE = 1.5      # 素材总时长/目标时长 ≤1.5 ⇒ 简单（§5.2 估算值，实测：k=3 目标 15s 时中位 1.20）
RATIO_COMPLEX = 3.0     # ≥3 ⇒ 复杂（§5.2 估算值，实测：k≥6 目标 15s 时中位 5.58 ⇒ 一旦素材多于目标就必然升档）
CONFLICT_COMPLEX = 2    # 一致性冲突 **≥2 项**才升档：实测 k=2 的真实子集 29% 有 ≥1 项冲突、
                        # k=5 时 84% 有 ≥1 项 ⇒ 单项冲突太常见，不足以当「属性冲突」的判据
# 画幅族容差 `ASPECT_FAMILY_TOL`（= `ASPECT_CLASH_TOL`）**只定义在 §8.4 画幅那一节**，
    # 这里是复用它的第二个消费者（分级器的「素材一致性」轴）。⚠️ 别在本节再写一份数字：
    # 两处容差一旦分叉，「族」这件事就会出现两个真相源（§23.100 记了这次合并的理由）。


def _grade_word_hits(text: str, words) -> "list[str]":
    """子串命中（中文无词边界，用户说的就是这些词本身）。保序去重。"""
    low = (text or "").lower()
    out = []
    for w in words:
        if w.lower() in low and w not in out:
            out.append(w)
    return out


def _cn_number(s: str):
    """中文数字 0~99（实测需求里真会出现：本机草稿名就叫「十五秒慢节奏Vlog」）。"""
    if not s:
        return None
    unit = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    if s == "十":
        return 10
    if s.startswith("十"):
        tail = unit.get(s[1:2])
        return 10 + tail if tail else None
    if s.endswith("十"):
        head = unit.get(s[0])
        return head * 10 if head else None
    if len(s) == 3 and s[1] == "十":
        head, tail = unit.get(s[0]), unit.get(s[2])
        return head * 10 + tail if head and tail else None
    return unit.get(s)


def parse_target_seconds(text: str):
    """从用户原话里解析**明确的目标时长（秒）**；说不清就返回 None（§8.2 binding ② 的唯一数值源）。

    ⛔ 歧义一律当「没说」：
       · 出现两个不同数值（「15 秒 30 秒两种版本」）⇒ None；
       · **区间**（「3-5秒」「3~5秒」「3到5秒」）⇒ None（区间不是明确时长）。
       判据不得比现实更严 —— 宁可不判也不能猜。

    ⚠️ 2026-10-22 实测踩到的两个坑（第一版真实解析全错）：
       ① 「1分30秒」被 `分+秒` 与 `秒` 两条正则**各匹配一次** ⇒ 得到 {90, 30} 两个值 ⇒ 误判成"没说"。
          修法：命中 `分+秒` 的片段先**抠掉**再扫单单位。
       ② 「3-5秒」只有一个数字带单位 ⇒ 第一版解析成 5.0s。区间必须先识别并整体丢弃。
    """
    import re
    if not text:
        return None
    t = str(text)
    # ⓪-pre 2026-11-17 真机：文件名里的数字不是时长（`stock_long_talking_91s.mp4` + 「剪 10 秒」
    #   曾得到 {91, 10} ⇒ 歧义 ⇒ None）⇒ 扫描前剔除路径与媒体文件名；普通「91 秒」不受影响。
    #   文件名先剔：路径后接中文且无空格时（`…mp4剪10秒`）必须只吃到扩展名，别吞掉后面的时长。
    t = re.sub(r"[^\s，。；;、）)\]】\"'“”]+\.(?:mp4|mov|mkv|avi|flv|wmv|webm|m4v|mpg|mpeg|"
               r"gif|jpg|jpeg|png|webp|heic|bmp|wav|mp3|m4a|aac|flac|ogg|zip|srt|ass|txt|json)"
               r"(?![A-Za-z0-9])", " ", t, flags=re.IGNORECASE)
    t = re.sub(r"(?:[A-Za-z]:[\\/]|\\\\)[^\s，。；;、）)\]】\"'“”]+", " ", t)
    t = re.sub(r"(?<![\w])/(?:[^\s/，。；;、）)\]】\"'“”]+/)+[^\s，。；;、）)\]】\"'“”]*", " ", t)
    found = []
    # ⓪ 区间整体丢弃（先抠掉，免得它的数字又被下面几条正则捞回来）
    t = re.sub(r"\d+(?:\.\d+)?\s*(?:[-~～]|到|至)\s*\d+(?:\.\d+)?\s*(?:秒钟|秒|s|sec|分钟|分)",
               " ", t, flags=re.IGNORECASE)
    # ⓪b ⭐ 2026-10-26 **真机用例**（§23.128）：「**位置**短语不是时长」✗ ——
    #    「前 3 秒放最抓人的那段」（用户明确说"前 3 秒"是指**首段位置**）实测被解析成 **3.0** ✗
    #    ⇒ 调用方把那条 18 秒的成片按 **3 秒** 绑 ⇒ `assert_output_duration` **假失败** ✗
    #    （真机那一轮模型被迫加 `AJ_ALLOW_DURATION_MISS` 才过得去 ✗ —— 与 ⑤ 的"假偏离"同一类病 ✓）。
    #    ⇒ 带位置标记（前/后/头/尾/末/第）的「N 秒/分钟」**先抠掉**再扫 ✓（与 ⓪ 区间先抠同一条思路 ✓）。
    #    ⚠️ 误伤的代价是**更宽**（该绑没绑 ⇒ 不 FAIL ✓），符合本函数「判据不得比现实更严、
    #      宁可不判也不能猜」的原则 ✓；模型要精确绑时长仍可写 `AJ_TARGET_SECONDS`（更权威 ✓）。
    t = re.sub(r"(?:前|后|头|尾|末|第)\s*(?:\d+(?:\.\d+)?|[一二三四五六七八九十两]{1,3})\s*"
               r"(?:秒钟|秒|s|sec|分钟|分)(?![a-z])", " ", t, flags=re.IGNORECASE)
    # ⓪c ⭐ 2026-10-27 **真机用例 9**（§23.129 · F15）：「**每 N 秒**」是**频率**，不是时长 ✗ ——
    #    「按 music.wav 的鼓点每 1 秒一刀，剪 15 秒」实测被解析成 **None** ✗：因为「每 1 秒」也进了
    #    候选（`found=[1.0, 15.0]`）⇒ 撞上"两个数值 ⇒ 当没说" ⇒ **整句报废** ✗
    #    ⇒ 后果比 F6 更隐蔽：**时长 binding 静默失效** ✓（成片正好 15.000s 是模型自己的本事 ✓，
    #      不是判据兜住的 ✗）。⇒ 频率/密度短语**先抠掉**再扫 ✓（与 ⓪ 区间、⓪b 位置同一条思路 ✓）。
    #    ⚠️ 只抠**带数字**或明写"每"的频率式 ✓ ⇒ ⛔ 不会误伤"剪 15 秒"这类真时长 ✗。
    t = re.sub(r"每\s*(?:\d+(?:\.\d+)?|[一二三四五六七八九十两]{1,3})\s*(?:秒钟|秒|s|sec|分钟|分)",
               " ", t, flags=re.IGNORECASE)
    t = re.sub(r"每(?:一)?秒|每分钟|每帧", " ", t)
    t = re.sub(r"(?:\d+(?:\.\d+)?|[一二三四五六七八九十两]{1,3})\s*(?:秒钟|秒|s|sec)\s*[一1]\s*"
               r"(?:刀|个|张|段|下|帧|镜|画面)", " ", t, flags=re.IGNORECASE)
    # ⓪d ⭐ 2026-11-19 真机（Stage 3 修订）：「保留它中间 1.5 秒」「第 5 镜改成 1.5 秒」是
    #    **单镜/单段的局部时长**，不是成片总时长 ✗。原话「删掉第 3 镜；第 5 镜太长，只保留它中间
    #    1.5 秒」被解析成 1.5s ⇒ `assert_output_duration` 假失败、模型白查一轮源码。
    #    ⇒ 带「中间」或「第 N 镜/段/刀」限定的时长短语先抠掉；短语里出现整片/成片/总长等
    #    全局标记时**不抠**（「第 3 镜删掉，整片保留 15 秒」仍要绑 15s）。
    def _drop_local_duration(m):
        span = m.group(0)
        if re.search(r"整片|全片|成片|总长|总共|一共|时长|输出|做成|剪成|剪个|剪一个", span):
            return span
        return " "

    t = re.sub(r"(?:中间|中段)\s*(?:\d+(?:\.\d+)?|[一二三四五六七八九十两]{1,3})\s*"
               r"(?:秒钟|秒|s|sec)(?![a-z])", " ", t, flags=re.IGNORECASE)
    t = re.sub(r"(?:(?:这|那|该|同一|第\s*(?:\d+(?:\.\d+)?|[一二三四五六七八九十两]{1,3}))\s*"
               r"(?:个)?(?:镜|镜头|段|刀))[^。；;！？!?]{0,18}?"
               r"(?:\d+(?:\.\d+)?|[一二三四五六七八九十两]{1,3})\s*(?:秒钟|秒|s|sec)(?![a-z])",
               _drop_local_duration, t, flags=re.IGNORECASE)
    # ⓪e ⭐ 2026-11-20 真机：「各剪 3 秒」「每段 3 秒」「每个镜头 3 秒」是**每段时长**，不是成片总长 ✗。
    #    「三素材各剪 3 秒」实测被解析成 3s ⇒ 预检把 9s 的 spec 判 FAIL，模型只好把
    #    `globals.duration_s` 改成 3 去迎合（成片仍 9s，留下 spec-drift）⇒ 先抠掉逐项时长。
    t = re.sub(r"(?:各|每)\s*(?:个|一)?\s*(?:镜头|镜|段|条|刀|支|素材|画面|视频)"
               r"[^。；;！？!?]{0,12}?(?:\d+(?:\.\d+)?|[一二三四五六七八九十两]{1,3})\s*"
               r"(?:秒钟|秒|s|sec)(?![a-z])", _drop_local_duration, t, flags=re.IGNORECASE)
    t = re.sub(r"各(?:自|别)?\s*(?:剪|取|用|留|放|来|给|做|切)\s*"
               r"(?:\d+(?:\.\d+)?|[一二三四五六七八九十两]{1,3})\s*"
               r"(?:秒钟|秒|s|sec)(?![a-z])", _drop_local_duration, t, flags=re.IGNORECASE)
    t = re.sub(r"(?:各|每(?:个)?)\s*(?:\d+(?:\.\d+)?|[一二三四五六七八九十两]{1,3})\s*"
               r"(?:秒钟|秒|s|sec)(?![a-z])", _drop_local_duration, t, flags=re.IGNORECASE)
    # ① 分+秒：「1分30秒」⇒ 90
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*分\s*(\d+(?:\.\d+)?)\s*秒", t):
        found.append(float(m.group(1)) * 60 + float(m.group(2)))
    t = re.sub(r"\d+(?:\.\d+)?\s*分\s*\d+(?:\.\d+)?\s*秒", " ", t)
    # ② 分钟：「2分钟」「1.5分」
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*分(?!\s*\d)", t):
        found.append(float(m.group(1)) * 60)
    # ③ 秒：「15秒」「15 s」「20sec」
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*(?:秒钟|秒|s|sec)(?![a-z])", t, re.IGNORECASE):
        found.append(float(m.group(1)))
    # ④ 中文数字：「十五秒」「二十秒」「十分钟」
    for m in re.finditer(r"([一二三四五六七八九十两]{1,3})\s*(?:秒钟|秒)", t):
        v = _cn_number(m.group(1))
        if v:
            found.append(float(v))
    for m in re.finditer(r"([一二三四五六七八九十两]{1,3})\s*分(?!\s*\d)", t):
        v = _cn_number(m.group(1))
        if v:
            found.append(float(v) * 60)
    if "半分钟" in t:
        found.append(30.0)
    vals = sorted({round(v, 3) for v in found if 0.2 <= v <= 3600})
    if len(vals) != 1:
        # ⭐ 2026-10-27（§23.129 · F15）兜底：多个候选里若**恰好一个**带"总时长"标记
        #    （整片/全片/成片/总长/总共/一共/时长/输出/做成/剪成 ✓）⇒ 它就是用户明说的那个 ✓。
        #    ⚠️ 标记**不在原话里**、或带标记的值**不止一个** ⇒ 仍按「歧义当没说」返回 None ✓
        #    （⛔ 判据不得比现实更严，也不得比现实更松 —— 「15 秒 30 秒两种版本」必须仍是 None ✓）。
        marked = {round(float(m.group(1)), 3) for m in re.finditer(
            r"(?:整片|全片|成片|总长|总共|一共|时长|输出|做成|剪成|剪成个|剪个|剪一个)\s*"
            r"(\d+(?:\.\d+)?)\s*(?:秒钟|秒)(?![a-z])", str(text), flags=re.IGNORECASE)}
        hit = [v for v in vals if v in marked]
        if len(hit) == 1 and 0.2 <= hit[0] <= 3600:
            return hit[0]
        return None                     # 没提 / 提了多个值 ⇒ 不算「明确说了时长」
    return vals[0]


def parse_request(text: str) -> dict:
    """需求侧的可计算事实（§5.2 的「需求描述明确度」一栏）。

    `explicit` = 时长/用途/调性三者命中的条数（0~3）；`struct` = 命中结构指令词；
    `vague` = 命中模糊词；`tone` = 命中调性族词**或通用色调形容词**（审美决策 ⇒ 按 §5.3 脚注，
    这类需求**不能是 T0**）；
    `clear` = 「需求算明确」（有时长/用途/调性**或**有结构指令，且没命中模糊词）。

    ⭐ 2026-11-02 感知分级升级（§1/§2）：`content` = 内容类词（⇒ 读图许可强制 yes）；
    `struct_complex` = 结构复杂度词（⇒ 至少 T1）；`category` = 品类（`plan_category` 同一实现 ⇒
    至少 T1）。三者**只作上浮信号**，⛔ 不进 `grade_signature` ✗。

    ⚠️ 2026-10-22 实测坑：调性族词表里含 **`叠化`**（它同时是 TransitionType 成员名），
       而 §5.3 脚注给的 T0 范例正是「把这三段接起来、**加叠化**、存成草稿」——
       若把 `叠化` 算成「审美决策」，那个范例会被判成 T1，**与文档自己的范例矛盾**。
       修法：命中 `GRADE_STRUCT_WORDS` 的词**一律不算调性词**（结构指令优先）。
    """
    text = str(text or "")
    tone_words = [w for w in _tone_index()
                  if w and w in text and w not in GRADE_STRUCT_WORDS]
    # ⭐ 通用色调形容词（"暖色调"这类）与素材库名字**两种口径都要认**：
    #    前者是用户说的话，后者是素材库的词——真机里只认后者 ⇒ 审美需求被判成"没有调性"（见上表注释）。
    for _w in GRADE_TONE_ADJECTIVES:
        if _w in text and _w not in GRADE_STRUCT_WORDS and not any(_w in _x for _x in tone_words):
            tone_words.append(_w)
    usage = _grade_word_hits(text, GRADE_USAGE_WORDS)
    struct = _grade_word_hits(text, GRADE_STRUCT_WORDS)
    vague = _grade_word_hits(text, GRADE_VAGUE_WORDS)
    content = _grade_word_hits(text, CONTENT_WORDS)
    struct_complex = _grade_word_hits(text, STRUCT_COMPLEX_WORDS)
    category = plan_category(text).get("category") or ""
    target = parse_target_seconds(text)
    explicit = (1 if target else 0) + (1 if usage else 0) + (1 if tone_words else 0)
    return {
        "text_len": len(text),
        "target_seconds": target,
        "usage_hits": usage,
        "struct_hits": struct,
        "vague_hits": vague,
        "tone_hits": tone_words[:6],
        "content_hits": content,
        "struct_complex_hits": struct_complex,
        "category": category,
        "explicit": explicit,
        "clear": bool((explicit or struct) and not vague),
    }


# ⭐ §23.128（F14，2026-10-26 真机用例 8）：**用户点名的素材是约束，不是建议** ✓
NAMED_ONLY_WORDS = ("只剪", "只用", "仅用", "只取", "只留", "只挑")


def named_materials(text, materials) -> "list[str]":
    """原话里**逐字点到**的素材名（按素材清单顺序 ✓ 去重 ✓）；没点名 ⇒ 空表 ✓。

    ⭐ 判据是**逐字命中**（`long.mp4` 必须原样出现 ✓）⇒ ⛔ 不猜同义词、不做模糊匹配 ✗：
    猜错会把"没点名"写成"点名了" ✗，那比不判还糟 ✓（本项目招牌失败模式 ✓）。
    """
    blob = str(text or "")
    if not blob:
        return []
    out = []
    for m in (materials or []):
        name = str((m or {}).get("name") or "")
        # 点名 BGM/音频不是「画面素材点名」（spec_request_miss 的 docstring 已如此约定，这里补上实现）
        if str((m or {}).get("kind") or "").strip().lower() == "audio":
            continue
        if name and name in blob and name not in out:
            out.append(name)
    return out


def named_materials_only(text) -> bool:
    """原话有没有**排他**语义（「只剪 X 和 Y」✓ ⇒ 成片画面里不许出现别的素材 ✓）。"""
    blob = str(text or "")
    return any(w in blob for w in NAMED_ONLY_WORDS)


EXPAND_MATERIAL_WORDS = (
    "可以加素材", "允许加素材", "可以补充素材", "可以补充", "可补充",
    "补充素材", "补充未用过", "加素材", "扩充素材", "不限于",
    "可以用别的", "可以用其他", "素材不够",
)
_NEGATION_WORDS = ("不", "别", "勿", "无需", "不要", "不用", "不能")


def material_expansion_allowed(text) -> bool:
    """原话是否**明确允许**在点名素材之外补充画面素材（只认肯定语义）。"""
    blob = str(text or "")
    if not blob:
        return False
    for word in EXPAND_MATERIAL_WORDS:
        start = 0
        while True:
            i = blob.find(word, start)
            if i < 0:
                break
            prefix = blob[max(0, i - 4):i]
            if not any(neg in prefix for neg in _NEGATION_WORDS):
                return True
            start = i + 1
    return False


def named_materials_line(named, only: bool = False) -> str:
    """`[AJ] materials …` 那一行的**值** ✓；⛔ 没点名 ⇒ **""**（不打印 ✓ 不打空行 ✓）。"""
    xs = [str(x) for x in (named or []) if str(x or "")]
    if not xs:
        return ""
    return "named=" + ",".join(xs) + (" 只剪=yes" if only else "")


def json_named_materials(content: dict, named, only: bool = False,
                         allow: bool = False) -> "list[str]":
    """§23.128（F14）：用户说「**只剪 X 和 Y**」，成片里却出现别的画面素材 ⇒ 报 ✓。

    ⭐ 真机用例 8 实测：用户说「只剪 `long.mp4` 和 `test.mp4`」✗，成片 **14 段里有 6 段**是
    `sharp.mp4` / `silent.mp4` / `s2.mp4` ✗ —— 模型**接着改上一轮的模板** ✓，只换了时长与结构、
    **没换 `MATERIALS` 槽位** ✗ ⇒ 而收尾汇报**一个字没提** ✗（最典型的那种静默偏离 ✓）。
    ⭐ 反证（同为真机 ✓）：同一会话里**新建**模板那一轮用的是 `test.mp4`×6 ＋ `long.mp4`×5 ✓
    ⇒ 它**做得到** ✓，翻在"复用旧模板"上 ✓（与 F11 同一个根 ✓）。

    ⛔ 没点名、或原话没有排他语义 ⇒ **一律不判** ✓（⛔ 不许把"不知道"判成"违规" ✗）。
    ⛔ `allow`（`--allow-material-scope` / 脚本 `allow_material_scope`）⇒ 跳过 ✓。
    ⭐ 2026-11-20 起只做提示：读数照发，但**不进 problems**（要求式读数不否决成片）。
    """
    if allow or not only or not named:
        return []
    want = {str(x) for x in named if str(x or "")}
    vids = {str(v.get("id") or ""): str(v.get("path") or "").replace("\\", "/").rsplit("/", 1)[-1]
            for v in ((content.get("materials") or {}).get("videos") or [])}
    used = []
    for _name, track in _iter_tracks(content):
        if (track or {}).get("type") != "video":
            continue
        for segment in (track or {}).get("segments") or []:
            name = vids.get(str((segment or {}).get("material_id") or ""), "")
            if name:
                used.append(name)
    extra = {n: used.count(n) for n in sorted(set(used)) if n not in want}
    if not extra:
        return []
    total = sum(extra.values())
    return [f"named_materials={len(used)} 段里有 {total} 段用了**你没点名的素材**（"
            + "、".join(f"{n}×{c}" for n, c in extra.items())
            + f"）—— 用户原话是「只剪」" + "/".join(sorted(want))
            + " ⇒ 核对一下：确实要用这些段，就在汇报里说清为什么、把选择权交回用户；"
              "不是有意的就换回点名的素材（⛔ 它不判失败；想静音提示可写 allow_material_scope = True）"]


def grade_materials(materials: "list[dict] | None") -> dict:
    """素材侧信号（§5.2 的「素材量 / 素材一致性」两栏）—— 感知期可算，无需需求文本。

    一致性三轴照 §5.2 原文（**同画幅 / 同色调 / 同节奏**），阈值全部**复用既有已校准常量**：
      · 色调 `MATERIAL_COLOR_SPREAD`（R/B 的 max/min，与 `json_material_advice` 同一口径，
        ⚠️ 只对有亮度的素材算 —— 纯黑/纯白素材的 R/B 是 0 或 1，参与进来会造出假冲突）；
      · 节奏 `MATERIAL_MOTION_PER_S` / `MATERIAL_STILL_PER_S`（同批里既有高运动又有近乎静止 ⇒ 冲突）。
    """
    mats = [m for m in (materials or []) if isinstance(m, dict)]
    vids = [m for m in mats if m.get("kind") == "video"]
    lit = [m for m in vids if m.get("brightness") is not None]
    detail = {"画幅": 0, "色调": 0, "节奏": 0}

    fams = []
    for m in vids:
        w, h = m.get("width"), m.get("height")
        if w and h:
            fams.append(("h" if w >= h else "v", w / h))
    for i in range(len(fams)):
        for j in range(i + 1, len(fams)):
            (oi, ri), (oj, rj) = fams[i], fams[j]
            if oi != oj or abs(ri - rj) / max(ri, rj) > ASPECT_FAMILY_TOL:
                detail["画幅"] = 1
    rb = []
    for m in lit:
        cc = m.get("color")
        if cc and len(cc) == 3 and cc[2]:
            rb.append(cc[0] / cc[2])
    if len(rb) >= 2 and min(rb) > 0 and max(rb) / min(rb) >= MATERIAL_COLOR_SPREAD:
        detail["色调"] = 1
    mo = [m.get("motion_per_s") for m in vids if m.get("motion_per_s") is not None]
    if mo and max(mo) >= MATERIAL_MOTION_PER_S and min(mo) <= MATERIAL_STILL_PER_S:
        detail["节奏"] = 1

    conflicts = sum(detail.values())
    clips = len(vids)
    seconds = round(sum(float(m.get("duration") or 0) for m in mats) / 1_000_000, 3)
    hint = "T1候选"
    if clips > CLIPS_COMPLEX or conflicts >= CONFLICT_COMPLEX:
        hint = "T2候选"
    elif clips <= CLIPS_SIMPLE and conflicts == 0:
        hint = "T0候选"
    return {"clips": clips, "seconds": seconds, "conflicts": conflicts,
            "conflict_detail": detail, "tier_hint": hint}


def grade_tier(material: dict, request: dict, seen: bool = False) -> dict:
    """三级触发（§5.3）—— **确定性分支，不是模型判断**。

    读法与理由（照 §5.2 的信号表 + §5.3 的触发列）：
      · **T2**：需求模糊（含模糊词，或既没时长/用途/调性、也没有结构指令）
                **或** 素材多（段数 > `CLIPS_COMPLEX`）**或** 属性冲突达 `CONFLICT_COMPLEX` 项
                **或** 取舍空间大（素材总时长/目标时长 ≥ `RATIO_COMPLEX`）。
        ⚠️ §5.3 那句话是「需求模糊 **或** 素材多且冲突」；这里按 §5.2 的信号表把「素材多」与
           「属性冲突」各算一条独立信号（每条自己到复杂档即成立）—— 因为 §5.2 明确把
           「属性冲突」列成**独立信号**，而它单独出现时（例如只有一条竖素材混在横素材里）
           确实要多花一次审美决策。实测命中率见档案 §23.99。
      · **T0**：需求明确（含时长或用途）**且**有结构指令（= 指令本身就是完整参数集，§5.3 脚注）
                **且** 无调性词（调性选择是审美决策 ⇒ 按 §5.3 脚注这类**按定义是 T1+**）
                **且** 素材少（≤ `CLIPS_SIMPLE`）**且** 无冲突 **且** 取舍空间小（≤ `RATIO_SIMPLE`
                或目标时长未知）。
        ⭐ 2026-11-05（P1-2 解耦）：T0 只省**结构推演与读图** ✓ ⛔ **不豁免 B1–B6 底线基线** ✗
        （L0 档仍有一条精简基线登记提醒 ✓ N1–N6 校验不分档 ✓）。
      · **T1**：其余（需求较明确 或 素材中等）。
      · `seen`（调用方历史命中）⇒ **T2 降一级到 T1**（§5.4「同类需求降级：用得越久越快」）。
        ⛔ 降级只到「跳过感知/跳过结构搭建」级 —— 见 `reuse_scope()`，**绝不产出"模板"**。
      · ⭐ 2026-11-02（§2 感知分级升级）：品类 / 结构复杂度词 ⇒ **至少 T1**；
        内容类词 ⇒ **强制 allow_read_image=yes**（档位不动，哪怕 seen 刚降级）。
        ⛔ 三条全是**上浮**：下调路径一条都不新增；⛔ 不进 `grade_signature`。
    """
    req = request or {}
    clips = int(material.get("clips") or 0)
    conflicts = int(material.get("conflicts") or 0)
    seconds = float(material.get("seconds") or 0)
    target = req.get("target_seconds")
    ratio = round(seconds / target, 2) if target else None

    t2 = []
    if req.get("vague_hits"):
        t2.append("需求含模糊词 " + "/".join(req["vague_hits"][:3]))
    if req.get("text_len") and not req.get("clear"):
        t2.append("需求里没有时长/用途/调性词，也没有结构指令 ⇒ 意图待定")
    if clips > CLIPS_COMPLEX:
        t2.append(f"素材 {clips} 段 > {CLIPS_COMPLEX}")
    if conflicts >= CONFLICT_COMPLEX:
        bad = [k for k, v in (material.get("conflict_detail") or {}).items() if v]
        t2.append(f"素材一致性冲突 {conflicts} 项（{'/'.join(bad)}）")
    if ratio is not None and ratio >= RATIO_COMPLEX:
        t2.append(f"素材总时长/目标时长 = {ratio:g} ≥ {RATIO_COMPLEX}")
    if t2:
        tier = "T2"
        reasons = t2
    elif (clips <= CLIPS_SIMPLE and conflicts == 0
          and (ratio is None or ratio <= RATIO_SIMPLE)
          and req.get("clear") and req.get("struct_hits") and not req.get("tone_hits")
          # ⭐ 2026-11-02（§2 只上浮）：品类 / 结构复杂度词 ⇒ **至少 T1**（⛔ 只上浮不下调 ✗）
          and not req.get("category") and not req.get("struct_complex_hits")):
        tier = "T0"
        bits = []
        if target:
            bits.append(f"含时长 {target:g}s")
        if req.get("usage_hits"):
            bits.append("含用途词 " + "/".join(req["usage_hits"][:2]))
        if req.get("struct_hits"):
            bits.append("含结构指令 " + "/".join(req["struct_hits"][:2]))
        room = f"{ratio:g} ≤ {RATIO_SIMPLE}" if ratio is not None else "未给目标时长"
        reasons = [f"需求明确（{'、'.join(bits)}）+ 无调性词（无需审美决策）；"
                   f"素材 {clips} 段无冲突；取舍空间 {room}"]
    else:
        tier = "T1"
        reasons = []
        if not req.get("text_len"):
            reasons.append("没拿到用户原话（调用方只能按素材侧判）⇒ 保守走 T1，不读图")
        if req.get("tone_hits"):
            reasons.append("需求命中了调性词（审美决策）⇒ 按 §5.3 脚注属 T1+，不是 T0")
        if clips > CLIPS_SIMPLE or conflicts:
            reasons.append(f"素材 {clips} 段/冲突 {conflicts} 项，不在 T0 的简单档")
        if ratio is not None and ratio > RATIO_SIMPLE:
            reasons.append(f"取舍空间 {ratio:g} > {RATIO_SIMPLE}")
        if not req.get("struct_hits"):
            reasons.append("需求里没有明确的结构指令 ⇒ 需要先定结构")
        if req.get("category"):
            reasons.append(f"品类={req['category']}（品类需求 ⇒ 至少 T1，⛔ 不下调）")
        if req.get("struct_complex_hits"):
            reasons.append(f"需求含结构复杂度词 {'/'.join(req['struct_complex_hits'][:3])}"
                           "（要定结构 ⇒ 至少 T1，⛔ 不下调）")
        reasons.append("未达 T2 的升级条件（无模糊词、素材未超复杂档、取舍空间未超复杂档）")
    # ⭐ 2026-11-02（§2）：品类**写进判定依据行** —— T1 支路已带「至少 T1」理由；T2 支路只记不调 ✓
    #    （判据仍是"只上浮"：已经是 T2 就没有再上的档了 ⇒ 这里只是让依据行看得见品类 ✓）。
    if tier == "T2" and req.get("category"):
        reasons.append(f"品类={req['category']}（品类需求 ⇒ 至少 T1；本已是 T2 ⇒ 只记不调）")
    if seen and tier == "T2":
        tier = "T1"
        reasons = ["同类需求做过（调用方历史命中）⇒ 降一级复用"] + reasons
    # ⭐ 2026-11-02（§1 读图按需求）：内容类词 ⇒ **许可必须 yes**（哪怕 T0/T1、哪怕 seen 刚降级）。
    #    ⛔ 只上浮不下调：档位不动、签名不动 ✗ —— 画面里是什么"必须看才知道" ⇒ 不许静默不看 ✗。
    if req.get("content_hits") and tier != "T2":
        reasons.append(f"需求含内容类词 {'/'.join(req['content_hits'][:3])}"
                       "（画面里是什么必须看才知道 ⇒ 强制 allow_read_image=yes）")
    return {
        "tier": tier,
        "reasons": reasons,
        "ratio": ratio,
        # ⭐ 合流点：只有 T2 允许看图；⭐ 2026-11-02 起内容类词**也强制 yes**（读图按需求 ✓）
        "allow_read_image": tier == "T2" or bool(req.get("content_hits")),
        "max_frames": READ_IMAGE_BUDGET,      # 唯一预算常量（2026-11-06 起 ≤20 张，见 READ_FRAMES）
        # ⭐ §23.124（P8-A，顺手修 P7）：这里**必须引用常量**，⛔ 不许再写一个 8 ✗ ——
        #    本行是 `READ_IMAGE_BUDGET` docstring 点名过的失败模式的**现役实例**：
        #    `grade_report` 真的会消费它（`reading_frames(..., limit=int(grade.get("max_frames")
        #    or READ_IMAGE_BUDGET))`）⇒ 两处一旦分叉，`--grade` 那条路与执行器就会给出**两个上限** ✗。
        #    ⚠️ 常量定义在本函数**之后**（模块级），但函数体是**调用时**才解析全局名 ⇒ 安全 ✓。
        "announce": grade_announce(tier, material, req),
    }


def grade_announce(tier: str, material: dict, request: dict) -> str:
    """升级告知文案（§5.4「升级要告知」）—— **数字全部来自实测信号**，不是套话。

    ⚠️ 用途是把等待变成「它在认真干活」（§5.4：优化重点不是缩短绝对时间，而是消灭无反馈空白）。
    T0/T1 保持极短（用户不需要知道内部流程）；T2 必须给**具体数字 + 预计时长**。
    """
    eta = GRADE_ETA_TEXT.get(tier, "")
    if tier == "T0":
        if request.get("content_hits"):
            return (f"素材 {material.get('clips')} 段且属性一致，"
                    f"我会先看关键帧确认画面内容，这次很快（{eta}）。")
        return f"素材 {material.get('clips')} 段且属性一致，这次很快（{eta}）。"
    if tier == "T1":
        if request.get("content_hits"):
            return f"素材 {material.get('clips')} 段，我会先看关键帧再出草稿（{eta}）。"
        return f"素材 {material.get('clips')} 段，我会顺一遍节奏与调性再出草稿（{eta}）。"
    clips = material.get("clips")
    bad = [k for k, v in (material.get("conflict_detail") or {}).items() if v]
    if bad:
        why = f"素材有 {clips} 段且{'、'.join(bad)}不一致"
    elif int(material.get("clips") or 0) > CLIPS_COMPLEX:
        why = f"素材有 {clips} 段"
    elif request.get("vague_hits"):
        why = "你的要求比较开放，取舍空间大"
    else:
        why = f"素材有 {clips} 段、需要多做几版取舍"
    return f"{why}，我需要多花点时间分析，{eta}。"


def reuse_scope(tier: str) -> "list[str]":
    """缓存复用的**边界**（§5.4「同类需求降级」+ §12 反范围）—— 一句话写死在这里，别口口相传。

    ✅ 允许复用：**跳过感知**（事实/关键帧按素材指纹复用，`aj_rescan` 与 V2 帧缓存已实现）、
       **跳过结构搭建**（模板脚本在固定路径，只换顶部参数）。
    ⛔ **不允许**：把上次的**产出**（调性选择 / 特效组合 / 节奏参数）当模板套用 ——
       §12 反范围否决「固定风格预设」的核心理由就是**封顶输出多样性**。
    """
    return ["跳过感知：素材指纹未变时直接复用事实与关键帧（0 次 ffmpeg）",
            "跳过结构搭建：模板在固定路径，只改顶部可替换参数",
            "⛔ 不复用产出本身（调性/特效/节奏参数每次都重新决策）"]


def reachable_frames(paths) -> "list[str]":
    """只留**当时真的在盘上**的帧路径（注入给模型之前逐个 `is_file()` 校验）。

    ⭐ §23.101：⛔ **绝不把死链路径交给模型** —— 死链让 `read_image` 白烧一步，
       更糟的是模型会以为自己看到了画面（比"看不到"危险得多）。文件不在 ⇒ **一律不给**，
       由调用方**明确降级**（"本运行没有可用帧 ⇒ 只能如实说看不到"），⛔ 不给假路径、⛔ 不许猜。
    ⛔ 这是「交付给模型之前」这条路径上的**唯一**实现（分级器那五个信号的纯函数里一个 IO 都不做；
       这里的 IO 只决定"给不给路径"，不参与任何判据 ⇒ 档位/阈值一个字都不变）。
    """
    out = []
    for p in (paths or []):
        try:
            if p and Path(str(p)).is_file():
                out.append(str(p))
        except (OSError, ValueError, TypeError):
            continue
    return out


def prune_facts_frames(facts) -> int:
    """把事实里**已经不在盘上**的关键帧路径剔掉（**就地**改这一份注入用的 dict），返回剔掉条数。

    ⛔ 事实文件本身**不动**（那是调用方写的；这里只处理"要注入给模型的那一份"，见 §23.101）。
    帧一条都不剩 ⇒ 连同 `keyframe_times` 一起摘掉（与探针"抽不到就不写这两个键"同一口径，
    ⛔ 不留一个空列表让模型以为"有帧但读不到"）。
    """
    dropped = 0
    for m in (facts or {}).get("materials") or []:
        if not isinstance(m, dict):
            continue
        paths = m.get("keyframes") or []
        if not paths:
            continue
        times = m.get("keyframe_times") or []
        keep = [(i, str(p)) for i, p in enumerate(paths) if reachable_frames([p])]
        if len(keep) == len(paths):
            continue
        dropped += len(paths) - len(keep)
        if keep:
            m["keyframes"] = [p for _i, p in keep]
            m["keyframe_times"] = [times[i] for i, _p in keep if i < len(times)]
        else:
            m.pop("keyframes", None)
            m.pop("keyframe_times", None)
    return dropped


def _read_frames_default() -> int:
    """`AJ_READ_FRAMES` 可覆盖（真机/回归调预算用）；非法/≤0 ⇒ 回默认 20。"""
    try:
        return max(1, int(os.environ.get("AJ_READ_FRAMES", "") or 20))
    except (TypeError, ValueError):
        return 20


READ_FRAMES = _read_frames_default()
"""next35 起**素材读图预算**：默认 20，`AJ_READ_FRAMES` 可覆盖。

⭐ **唯一出处** —— ⛔ 别在 `reading_frames` / `granted_frames` / `--grade` 行 / 执行器里
再各写一个 20（本项目招牌失败模式：「同一个数字三处各写一遍，改一处另两处不动」）。
样片开场帧**不占**这份预算：另由 `SAMPLE_OPEN_MAX_READ`（≤12）单独发放（2026-11-06 真机修正；
旧注释“材料帧与样片开场帧共享一份 20”已作废）。
"""
SAMPLE_OPEN_MAX_READ = 12
"""样片开场帧**单独一份**预算的上限（0–3s @4fps = 12）——⛔ 不占素材 `READ_FRAMES`。"""

GRANT_ALLOC_VERSION = 2
"""冻结档清单的**分配口径版本**：v2 起点名素材先发 2 张（2026-11-20 A2 单变量）。

旧档（无 `grant_v`）按 v1 读 ⇒ 现算清单时**不沿用旧 `granted`**（否则同题复跑仍是一素材一张，
改动等于没生效）。同版本内照旧合并（保留点播帧 §23.125）。
"""

READ_IMAGE_BUDGET = READ_FRAMES
"""⛔ **DEPRECATED 兼容名**（旧调用点/回归还在用）：值恒等于 `READ_FRAMES`。

新代码一律用 `READ_FRAMES`；保留它只为「旧脚本/旧回归不炸」——⛔ 别再基于它算第二个预算。
"""


def frame_budget(allow_read_image: bool = True, limit: int = READ_FRAMES) -> int:
    """⛔ **DEPRECATED**：许可概念已取消。保留这个函数只为旧调用点不炸。

    新代码直接用 `READ_FRAMES`；`allow_read_image` 参数**被忽略**（永远返回 `limit`）。
    """
    return int(limit)


def granted_frames(materials: "list[dict] | None", allow: bool = True,
                   limit: int = READ_FRAMES, hook_first: bool = False,
                   sample_frames: "list[dict] | None" = None,
                   priority: "list[str] | None" = None,
                   priority_each: int = 2) -> "list[dict]":
    """本轮**读图清单**：样片开场帧 ≤12 **另算**（⛔ 不占素材预算），素材按「轮转发」发满 `limit`。

    - `allow` 仅为兼容旧调用点保留，**被忽略**（next35 起永远允许读）；
    - 样片帧在清单里带 `material="sample:<名字>"`，与素材帧同形（`material/at/path`）；
    - 与 `reading_frames` **同源**（同一个可达性校验、同一个截断），⛔ 不做第二套；
    - `priority` 是用户**点名**的素材名：这些素材先发 `priority_each` 张（默认 2），
      余量再按轮转给其他素材。用户原话点名 >1 段“每段至少看 2 张”时靠它兑现。
    """
    limit = int(limit)
    sample = [f for f in (sample_frames or [])
              if isinstance(f, dict) and str(f.get("path") or "")][:SAMPLE_OPEN_MAX_READ]
    out = list(sample)
    out.extend(reading_frames(materials, limit=max(0, limit), hook_first=hook_first,
                              priority=priority, priority_each=priority_each))
    return out


def sample_opening_frames(facts: "dict | None") -> "list[dict]":
    """事实里的样片开场帧 → 读图清单同形的 `[{material, at, path}]`；没有 ⇒ 空表。

    ⛔ 只读、绝不抛（样片缺席是常态）；样片名取 `facts.sample.sample.name`（没有就给 "sample"）。
    """
    s = (facts or {}).get("sample") or {}
    if not isinstance(s, dict):
        return []
    name = str(((s.get("sample") or {}).get("name") if isinstance(s.get("sample"), dict) else "")
               or "sample")
    out = []
    for f in (s.get("opening_frames") or []):
        if isinstance(f, dict) and f.get("file"):
            out.append({"material": f"sample:{name}", "at": f.get("t_s"),
                        "path": str(f.get("file")), "sample": True})
    return out


def union_sample_grants(paths, facts: "dict | None",
                        limit: int = SAMPLE_OPEN_MAX_READ) -> "list[str]":
    """把事实里的**样片开场帧**并进读图清单（去重、只加前 `limit` 条，幂等）。

    ⭐ 2026-11-10 真机：冻结档是**意图时刻**的快照，样片往往到执行期才分析完 ⇒
    `[AJ] input` 只读冻结档会显示「样片 0」，而工具层已按活事实放行（同一轮两种口径 ✗）。
    清单 = 冻结档清单 ∪ 事实样片开场帧，与工具层白名单同源。
    """
    out = [str(p) for p in (paths or []) if str(p)]
    seen = set(out)
    for f in sample_opening_frames(facts)[:max(0, int(limit))]:
        p = str(f.get("path") or "")
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def keep_only_granted(facts: dict, granted_paths) -> int:
    """把事实（**注入副本**）里的帧裁到本轮 `granted` 清单：材料帧 + 样片开场帧一起裁。

    返回保留下来的总条数。⛔ 只动这份副本；事实文件本身不写（与旧 `strip_facts_frames` 同口径）。
    """
    keep = {str(p) for p in (granted_paths or []) if str(p)}
    kept = 0
    for m in (facts.get("materials") or []):
        if not isinstance(m, dict):
            continue
        paths = m.get("keyframes") or []
        if not paths:
            continue
        times = list(m.get("keyframe_times") or [])
        idx = [i for i, p in enumerate(paths) if str(p) in keep]
        kept += len(idx)
        if idx:
            m["keyframes"] = [paths[i] for i in idx]
            if times:
                m["keyframe_times"] = [times[i] for i in idx if i < len(times)]
        else:
            m.pop("keyframes", None)
            m.pop("keyframe_times", None)
    s = facts.get("sample")
    if isinstance(s, dict) and isinstance(s.get("opening_frames"), list):
        s["opening_frames"] = [f for f in s["opening_frames"]
                               if isinstance(f, dict) and str(f.get("file")) in keep]
        kept += len(s["opening_frames"])
    return kept


def withheld_frames(materials: "list[dict] | None", granted: "list[dict] | None") -> int:
    """盘上**可达但本次没发**的张数 —— 只用于**如实告知**（⛔ 一条路径都不给）。

    ⭐ 2026-10-24（§23.119）真机实测：`read_image` 用了 **13 次** ✗（声明上限 ≤8），其中 2 次是
    **清单外的帧时间** ✗ —— 发放清单只有 8 条，而盘上其余帧仍然在，模型能顺着 `<时刻>.jpg`
    的命名规律**猜出**路径。真正的硬拦在两处：执行器侧 `strip_facts_frames`（裁掉注入副本里的
    帧路径 ✓）与 `save_freeze(..., materials=…)`（把发放清单冻进 `granted` ⇒ 事后可稽核 ✓）。
    """
    if granted is None:
        return 0
    return max(0, len(reading_frames(materials, limit=10 ** 9)) - len(granted))


def strip_facts_frames(facts: dict, allow: bool, limit: int = READ_IMAGE_BUDGET,
                       hook_first: bool = False,
                       priority: "list[str] | None" = None,
                       priority_each: int = 2) -> "tuple[int, int]":
    """⭐ 执行器侧**硬拦**：按本次许可裁剪「要注入给脚本」的关键帧路径。

    返回 `(剔掉条数, 留下条数)`。⛔ 只动这一份"要交给模型的副本"，**事实文件本身不写** ——
    事实是**每个素材夹一份**的长期数据，许可是**每个运行一份**的临时结论，写回去就串味了。

    - `allow=False`（T0/T1）⇒ 一条都不留：脚本里 `AJ_FACTS[...]["keyframes"]` 变空 ⇒ 模型
      **连路径都拿不到**（`--grade` 那句"一次都不许调"这次由代码兜住 ✓）；
    - `allow=True` ⇒ 总数 ≤ `limit`，且留的**就是 `reading_frames` 发的那几张**（§23.125 起
      两边共用 `pick_frame_indices` **同一实现** ✓ ⇒ ⛔ 不会出现"注入的帧"与"发出的帧"两套 ✗）；
    - ⭐ 2026-11-02（§1 推帧）：`hook_first` 必须与 `--grade` 行**同一个值**（调用方从冻结档的
      `hook_first` 字段取 ✓）⇒ 注入的帧就是清单上那几张、同一顺序 ✓（同源纪律不变 ✓）；
    - ⭐ `keyframe_times` 与 `keyframes` **同生同死**：截断就一起截断、剔光就一起摘掉 ——
      与探针（"抽不到就不写这两个键"）/ §23.101 的 `prune_facts_frames` **同一口径** ✓
      ⛔ 不许留"有时刻没路径"的半截状态（那等于告诉模型"这儿有帧、你自己去拼路径" ✗）。
    """
    mats = [m for m in (facts.get("materials") or []) if isinstance(m, dict)]
    if not mats:
        return (0, 0)
    budget = frame_budget(allow, limit)
    want: dict = {}
    if budget:
        for mi, fi in pick_frame_indices(mats, limit, hook_first=hook_first,
                                         priority=priority, priority_each=priority_each):
            want.setdefault(mi, set()).add(fi)
    kept_total = 0
    dropped = 0
    for mi, m in enumerate(mats):
        paths = m.get("keyframes") or []
        if not paths:
            continue
        times = list(m.get("keyframe_times") or [])
        keep_idx = sorted(want.get(mi, ()))
        keep = [paths[i] for i in keep_idx]
        dropped += len(paths) - len(keep)
        kept_total += len(keep)
        if keep:
            m["keyframes"] = keep
            if times:
                m["keyframe_times"] = [times[i] for i in keep_idx if i < len(times)]
        else:
            m.pop("keyframes", None)
            m.pop("keyframe_times", None)
    return (dropped, kept_total)


def _frame_pref_order(m: dict, hook_first: bool = False) -> "list[int]":
    """同一素材内部**先看哪张**：高光中心 → 中段 → 尾 → 首。⛔ **首帧排最后** ✗（§23.122 实测的盲区）。

    ⭐ 2026-11-02（§1 推帧）：`hook_first=True`（读图按需求）⇒ 高光窗口**按峰值运动降序**排
    （钩子候选段优先 —— 名单前几张就是"最可能是想看的那段" ✓）；默认口径**逐字不变** ✓。

    判据只用两个**现成**字段，⛔ 不引新数据 ✗：
    - `visual.highlights`（运动型高光窗口 ✓ 可以为空 —— 那不算失败 ✓；每窗带 `peak` 峰值运动 ✓）；
    - `keyframe_times`：`aj_probe.keyframe_times` 的构造是 `[首(0), 中(dur/2), 尾(dur−0.05)] + 高光中心`
      ⇒ **索引 1 就是中段** ✓（连索引 1 都没有 ⇒ 退回"位置靠中间" ✓）。
    """
    n = len(m.get("keyframes") or [])
    if n <= 0:
        return []
    times = list(m.get("keyframe_times") or [])

    def _t(i):
        try:
            return float(times[i])
        except (IndexError, TypeError, ValueError):
            return None

    mid = _t(1)
    if mid is None:
        mid = _t(0)
    wins = []
    for w in ((m.get("visual") or {}).get("highlights") or []):
        if isinstance(w, dict) and w.get("start") is not None and w.get("end") is not None:
            try:
                peak = float(w.get("peak") or 0)
            except (TypeError, ValueError):
                peak = 0.0
            wins.append((float(w["start"]), float(w["end"]), peak))
    if hook_first:
        wins.sort(key=lambda w: -w[2])          # 峰值最强的高光段先看 ✓（稳定排序 ✓ 峰同保持原序 ✓）

    def _key(i):
        t = _t(i)
        if t is None:
            return (2, float(i))                        # 没时刻 ⇒ 排最后（但仍是候选 ✓ 不丢）
        for a, b, _p in wins:
            if a - 0.25 <= t <= b + 0.25:               # 落在高光窗口里（容忍边界 ✓）
                return (0, abs(t - (a + b) / 2.0))
        if mid is None:
            return (1, abs(i - (n - 1) / 2.0))          # 连时刻都没有 ⇒ 退到"位置靠中间" ✓
        return (1, abs(t - mid))                        # 中段(距离 0) → 尾 → 首 ✓
    return sorted(range(n), key=_key)


def _hook_strength(m: dict):
    """读图按需求时的**素材排序键**：最强高光峰值（没有高光 ⇒ `None` ⇒ 排后面、原序不变 ✓）。"""
    peaks = []
    for w in ((m.get("visual") or {}).get("highlights") or []):
        if isinstance(w, dict):
            try:
                peaks.append(float(w.get("peak") or 0))
            except (TypeError, ValueError):
                pass
    return max(peaks) if peaks else None


def pick_frame_indices(materials, limit: int = READ_IMAGE_BUDGET,
                       hook_first: bool = False,
                       priority: "list[str] | None" = None,
                       priority_each: int = 2) -> "list[tuple[int, int]]":
    """⭐ §23.125（P8-B / 收口 P6）：**轮流发**的**唯一**选取实现 ⇒ 返回 `[(素材序, 帧序), …]`。

    - 默认每轮给每个素材各发 1 张（顺序＝素材在事实里的顺序 ✓），发满 `limit` 即止；
    - 素材内部先发**高光中心 → 中段 → 尾 → 首**（`_frame_pref_order` ✓）⇒ ⛔ 不再"先把第一个素材发满" ✗；
    - ⭐ 2026-11-02（§1 推帧）：`hook_first=True` ⇒ 素材**按最强高光峰值降序**轮流发
      （钩子候选段优先 ✓；无高光的素材排后、原序不变 ✓ —— 稳定排序 ✓）；
    - ⭐ 2026-11-20：`priority` 里的**点名素材**先各发 `priority_each` 张（默认 2），余量再给
      其他素材轮转 ⇒ 用户说“先看每段至少 2 张”时清单里真有第二张；点名数太多时
      按 `limit // 点名数` 自动降到 1，保证不把其他素材饿死；
    - 每条路径都先过 `reachable_frames`（现在还在盘上 ✓ 死链一条不给 ✓）。

    ⚠️ 真机实测（§23.122）：12 素材 / 38 张可达帧，旧口径（素材优先、先到先得）**只覆盖 3 个素材** ✗；
    改成轮流发 ⇒ **覆盖 8 个素材** ✓（预算没变、一张没多发 ✓）。
    """
    mats = [m for m in (materials or []) if isinstance(m, dict)]
    per = []
    for mi, m in enumerate(mats):
        paths = m.get("keyframes") or []
        if not paths:
            continue
        alive = set(reachable_frames(paths))
        order = [i for i in _frame_pref_order(m, hook_first=hook_first) if str(paths[i]) in alive]
        if order:
            per.append((mi, order))
    if hook_first:
        def _rank(item):
            s = _hook_strength(mats[item[0]])
            return (s is None, -(s if s is not None else 0.0))
        per.sort(key=_rank)

    cap = int(limit)
    prio = [str(x) for x in (priority or []) if str(x)]
    prio_set = set(prio)
    each = max(1, int(priority_each))
    if prio:
        # 点名 20 段时 2 张/段会吃光预算、其他素材全饿死 ⇒ 按预算自动降到 1。
        each = max(1, min(each, cap // max(1, len(prio_set))))
    out = []
    used = set()

    def _take(mi: int, order: list, want: int) -> int:
        taken = 0
        for fi in order:
            if len(out) >= cap or taken >= want:
                break
            if (mi, fi) in used:
                continue
            out.append((mi, fi))
            used.add((mi, fi))
            taken += 1
        return taken

    if prio:
        for mi, order in per:
            if str(mats[mi].get("name") or "") in prio_set:
                _take(mi, order, each)
        # 余量先给没点名的素材各 1 张，避免点名素材独占第三、四张。
        for mi, order in per:
            if str(mats[mi].get("name") or "") not in prio_set:
                _take(mi, order, 1)
                if len(out) >= cap:
                    break
    # 最后按轮转把剩余预算发完（含点名素材的额外帧）。
    cursor = {mi: 0 for mi, _ in per}
    while len(out) < cap and per:
        progressed = False
        for mi, order in per:
            c = cursor[mi]
            while c < len(order) and (mi, order[c]) in used:
                c += 1
            if c < len(order):
                out.append((mi, order[c]))
                used.add((mi, order[c]))
                cursor[mi] = c + 1
                progressed = True
                if len(out) >= cap:
                    break
        if not progressed:
            break
    return out


def reading_frames(materials: "list[dict] | None", limit: int = READ_IMAGE_BUDGET,
                   hook_first: bool = False,
                   priority: "list[str] | None" = None,
                   priority_each: int = 2) -> "list[dict]":
    """⭐ 合流点的另一半：**感知层提供"看什么图"**（选取＝`pick_frame_indices` **同一实现** ✓）。

    直接输出 V2 已抽好的关键帧路径（`keyframes` + `keyframe_times`，高光中心 + 首/中/尾），
    ⛔ **不在这里另抽一套帧**（`aj_probe.probe_keyframes` 是唯一实现，且带指纹缓存）。
    总张数按 `READ_FRAMES` 截断（≤20 ✓），**顺序＝轮流发** ⇒ 前 4 条就是 4 个**不同**素材 ✓。
    ⭐ 2026-11-02（§1 推帧）：`hook_first=True` ⇒ 钩子候选段优先（见 `pick_frame_indices` ✓），
    ⛔ 调用方**必须**与注入侧（`strip_facts_frames`）用**同一个值** ⇒ 注入的帧就是发出的帧 ✓。
    ⭐ 2026-11-20：`priority`（用户点名素材）先各发 `priority_each` 张；冻结档/注入/展示行
       必须用**同一份点名表**，否则清单与实际放行会分叉。
    ⭐ §23.101：**每条路径都先校验"现在还在不在"**（`reachable_frames`）——
       不存在的路径一条都不给（宁可少给，绝不把死链交给模型）。
    """
    mats = [m for m in (materials or []) if isinstance(m, dict)]
    out = []
    for mi, fi in pick_frame_indices(mats, limit, hook_first=hook_first,
                                     priority=priority, priority_each=priority_each):
        m = mats[mi]
        paths = m.get("keyframes") or []
        times = m.get("keyframe_times") or []
        t = times[fi] if fi < len(times) else None
        out.append({"material": m.get("name"), "at": t, "path": str(paths[fi])})
    return out


def grade_overall(materials: "list[dict] | None", text: str = "", target_seconds=None,
                  history: "dict | None" = None) -> dict:
    """一次算完：素材侧 + 需求侧 ⇒ 最终档。**三个落点共用这一个入口**（别做两套）。

    `history` = 调用方历史表（`aj-grade-history.json` 的内容），只用它的键判断「这类需求做过没」。
    """
    req = parse_request(text)
    if target_seconds and not req.get("target_seconds"):
        # 脚本显式声明了 `AJ_TARGET_SECONDS` ⇒ 它比原话解析更权威（模型可能只转述了部分原话）
        try:
            req["target_seconds"] = float(target_seconds)
            req["explicit"] = max(int(req.get("explicit") or 0), 1)
        except (TypeError, ValueError):
            pass
    material = grade_materials(materials)
    sig = grade_signature(req, material)
    seen = bool(isinstance(history, dict) and history.get(sig))
    out = grade_tier(material, req, seen=seen)
    out["material"] = material
    out["request"] = req
    out["signature"] = sig
    out["seen"] = seen
    out["reuse_scope"] = reuse_scope(out["tier"])
    return out


def grade_signature(request: dict, material: "dict | None" = None) -> str:
    """「这类需求」的签名：只记**可枚举的类型位**，⛔ 不记用户原话（隐私 + 体积）。

    ⚠️ 2026-10-22 决定把**素材形态**也算进签名（段数档 + 冲突数 + 需求位）。
       理由：签名只用来判「同类需求做过没」，而 `seen` 会让 T2 **降一级到 T1 ⇒ 不读图**。
       若签名只看需求文本，那么「同一句模糊需求 + **换了一批素材**」也会命中 ⇒ 新素材的画面
       一次都没看过就被降级 —— 正是本项目最恨的**静默降级**。
       代价：命中率下降（同类需求 + 同类素材形态才降级），换来的确定性值得。
    """
    req = request or {}
    clips = int((material or {}).get("clips") or 0)
    bucket = "0-5" if clips <= 5 else ("6-10" if clips <= 10 else "11+")
    return "/".join([
        "tone" if req.get("tone_hits") else "-",
        "usage" if req.get("usage_hits") else "-",
        "struct" if req.get("struct_hits") else "-",
        "target" if req.get("target_seconds") else "-",
        "vague" if req.get("vague_hits") else "-",
        f"clips{bucket}",
        f"conf{int((material or {}).get('conflicts') or 0)}",
    ])


def grade_history_enabled(history_path=None) -> bool:
    """A/B 开关：历史**既不读也不写**（同名需求也能复现 T2）。

    判定顺序：环境变量 `AJ_GRADE_HISTORY` > 同目录 `aj-config.json` 的 `grade_history`。
    ⛔ 为什么要有它（2026-10-31 真机）：`aj-grade-history.json` 被企业 DLP 加密成 `.IPGSD` 兄弟后，
    PowerShell 删不掉（删完计数仍在）⇒ A/B 第二轮必被「同类需求做过」降级到 T1，
    而 T2 模型覆盖**只作用于 T2** ⇒ 整个 A/B 白跑。文件删不动，就让判定侧不读。
    ⛔ 为什么还要配置项：应用是安装器/桌面拉起的，shell 里的环境变量进不到进程（真机三次都卡在这）。
    """
    import os
    env = os.environ.get("AJ_GRADE_HISTORY", "").strip().lower()
    if env in ("0", "off", "false"):
        return False
    if env:
        return True
    if history_path:
        try:
            cfg = json.loads(Path(history_path).with_name("aj-config.json").read_text(encoding="utf-8-sig"))
            if isinstance(cfg, dict) and str(cfg.get("grade_history", "")).strip().lower() in ("0", "off", "false"):
                return False
        except Exception:                                   # noqa: BLE001
            pass
    return True


def load_history(path) -> dict:
    """读调用方历史表；读不到/坏了 ⇒ 空表（**绝不抛异常**：它只用来降级，不是判据）。"""
    if not grade_history_enabled(path):
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:                                       # noqa: BLE001
        return {}


def record_history(path, signature: str) -> bool:
    """记一次「这类需求做过」；上限 `GRADE_HISTORY_MAX` 条（按最近使用裁剪）。**失败静默。**"""
    if not grade_history_enabled(path):
        return False
    if not path or not signature:
        return False
    try:
        data = load_history(path)
        data[signature] = int(data.get(signature) or 0) + 1
        if len(data) > GRADE_HISTORY_MAX:
            for key in list(data)[:len(data) - GRADE_HISTORY_MAX]:
                data.pop(key, None)
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        # ⛔ AJ 自有 JSON ⇒ 带 BOM（PS 5.1 不带 -Encoding 时按 ANSI 读，无 BOM 会解错并回显全文）
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8-sig")
        import os
        os.replace(tmp, target)
        return True
    except Exception:                                       # noqa: BLE001
        return False


# ── §23.146（第三轮核查 P4）：**本轮第几次运行**（观测用，⛔ 不进任何判定 ✗）──────────
# 为什么需要它：真机「脚本失败约 10 次才收敛」只有口述 ✓，改前/改后**没有基线可比** ✗。
# ⚠️ 计数只落**独立文件** `aj-run-counts.json`，与任何产物**完全解耦** ✓ ——
#    混进冻结/历史会让"加一个计数字段"牵动它们的指纹自洽与回归锁 ✗。
# ⚠️ 风险（评审 §11 第 4 条）：`run=#3` 若被模型当成 KPI ⇒ 可能促使它**跳过检查** ✗
#    ⇒ 只打印、⛔ 不进任何判定 ✗、⛔ 不写进产物 ✗。
RUN_COUNTS_MAX = 50


def run_counts_path(facts_path) -> Path:
    """`aj-run-counts.json` 的路径（与 `aj-facts.json` 同目录 ✓）。"""
    return Path(facts_path).with_name("aj-run-counts.json") if facts_path else Path("")


def today_stamp() -> str:
    """`YYYYMMDD`（跑数计数按天切 ✓ —— 跨天重跑算新的一轮，⛔ 不累计到昨天 ✗）。"""
    import time
    return time.strftime("%Y%m%d")


def bump_run_count(path, key: str) -> int:
    """把 `key`（轮次指纹｜日期）这一次算成"第几次运行"并返回序号 ✓（失败 ⇒ 0，⛔ 不抛 ✗）。"""
    if not path or not key:
        return 0
    try:
        target = Path(path)
        try:
            data = json.loads(target.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                data = {}
        except Exception:                                   # noqa: BLE001
            data = {}
        data[key] = int(data.get(key) or 0) + 1
        if len(data) > RUN_COUNTS_MAX:
            for old in list(data)[:len(data) - RUN_COUNTS_MAX]:
                data.pop(old, None)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8-sig")
        import os
        os.replace(tmp, target)
        return int(data[key])
    except Exception:                                       # noqa: BLE001
        return 0


# ── ⭐ §23.158（L2 欠账）：**失败防抖** ──────────────────────────────────────────────
# 真机病根（第十四~二十二轮反复出现）：模型同一个错**连着犯**（同一行 `tim()` 端点取整、同一个
#   `SegmentOverlap`、同一个参数名写错）⇒ 它每次只改**一个字符**重跑 ⇒ 一步一错，一轮烧掉十几步 ✗。
#   根因不是它笨，而是**没人告诉它"这个错已经第 3 次了"** —— `[AJ] warn` 每次都是孤立的一句话 ✓。
# 修法：把**上一次失败的签名**记在盘上（`aj-run-state.json`，与事实同级），同样的签名连续出现第 2 次
#   起加一句「先一次性读全再改」；一旦成功就清零 ✓（所以它只惩罚"原地打转"，不惩罚正常迭代）。
RUN_STATE_NAME = "aj-run-state.json"
RUN_STATE_DEBOUNCE_AT = 2      # 连续第几次起开始喊（1 ⇒ 第一次就喊＝噪音；2 ⇒ 恰好"在原地打转"）
RUN_STATE_MAX = 8              # ⭐ 最多同时记 8 个**不同**错误的连续计数（交替出现不互相冲掉）


def failure_signature(signature) -> str:
    """把一条失败压成**可比较的类**：去路径、去具体数字（时间/时长/行号/计数）。

    ⭐ 2026-10-31 真机（快闪那一轮 103 调用 / 16 失败）：同一个 `SegmentOverlap` 只在
       `[start: 0, end: 1000000]` 与 `[start: 14977000, end: 15975000]` 之间换数字，
       旧签名（原文前 160 字）**每次都不同** ⇒ 防抖永远只喊到 x2，模型照样原地打转 ✗。
       规范：路径 → `<path>`、数字（含小数）→ `#`、空白折叠。
    ⛔ 只归一**数字与路径**：文字部分必须保留 —— 不同错误的文字不同，不许被合并 ✗。
    """
    s = re.sub(r"\s+", " ", str(signature or "")).strip()
    s = re.sub(r"[A-Za-z]:\\[^\s'\"，。；）)]+", "<path>", s)
    s = re.sub(r"\d+(?:\.\d+)?", "#", s)
    return s[:200]


def run_state_path(facts_path) -> str:
    if not facts_path:
        return ""
    return str(Path(facts_path).with_name(RUN_STATE_NAME))


def _load_run_state(path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except Exception:                                       # noqa: BLE001
        return {"items": {}}
    if not isinstance(data, dict):
        return {"items": {}}
    items = data.get("items")
    if isinstance(items, dict):
        return {"items": {str(k): v for k, v in items.items() if isinstance(v, dict)}}
    old_sig = str(data.get("sig") or "")
    if old_sig:                                             # 旧格式（单槽）迁移
        return {"items": {old_sig: {"count": int(data.get("count") or 0),
                                    "at": int(data.get("at") or 0)}}}
    return {"items": {}}


def note_failure(facts_path, signature: str) -> dict:
    """记一次失败 ⇒ `{"count": n, "same": bool}`。失败本身**绝不抛**。

    ⭐ 2026-10-31：状态从**单槽**（一个 sig）改成**按类计数**（最多 8 类）——
       真机里 `SegmentOverlap` 与 `checks-failed` 交替出现，单槽会互相把计数清零 ✗
       ⇒ 模型永远收不到"这个错已经是第 N 次"的信号。
    """
    sig = failure_signature(signature)
    if not sig:
        return {"count": 0, "same": False}
    path = run_state_path(facts_path)
    if not path:
        return {"count": 1, "same": False}
    try:
        items = _load_run_state(path)["items"]
        now = int(time.time())
        count = int((items.get(sig) or {}).get("count") or 0) + 1
        items[sig] = {"count": count, "at": now}
        if len(items) > RUN_STATE_MAX:                      # 只留最近的 8 类
            for key in sorted(items, key=lambda k: items[k].get("at") or 0)[:len(items) - RUN_STATE_MAX]:
                items.pop(key, None)
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps({"items": items}, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, target)
        return {"count": count, "same": count > 1}
    except Exception:                                       # noqa: BLE001
        return {"count": 1, "same": False}


def note_success(facts_path) -> None:
    """成功一次 ⇒ 清掉防抖状态（⛔ 不要"今天总共错了几次"，那只会变成噪音）。"""
    path = run_state_path(facts_path)
    if not path:
        return
    try:
        target = Path(path)
        if target.is_file():
            target.unlink()
    except Exception:                                       # noqa: BLE001
        pass


def debounce_note(count: int, signature: str) -> str:
    """连续第 `count` 次同一个错 ⇒ 给一句**能照着做**的话（⛔ 不是「请注意」）。"""
    text = (
        f"same-error-x{count}=同一个错已经连续第 {count} 次了（`{str(signature)[:120]}`）⇒ "
        "⭐ **先一次性读全再改**：把脚本整段读一遍（别只看报错那一行），把同类问题**一次改清**，"
        "再整体重跑一次；⛔ 别再「改一个字符就重跑」（实测那样一轮会烧掉十几步，越改越乱）")
    # ⭐ 2026-10-31：到第 3 次还只喊「读全再改」不够 —— 真机里它继续做同一种局部小改。
    if int(count) >= 3:
        text += (f"；⚠️ 这已经是第 {count} 次：局部小改无效 ⇒ **停下来换写法**"
                 "（换一段素材 / 换一个时间基准 / 换一个接口），"
                 f"⛔ 不要再试第 {int(count) + 1} 次同样的改法")
    return text


# ── §5.4 运行内**冻结**（2026-10-22 真机修正，档案 §23.100）────────────────────────
# 真机缺陷（T2 那次，原话「用 D:\materials 整个素材夹，帮我弄得酷炫一点」）：
#   同一个运行里先是 `[GRADE] tier=T2 allow_read_image=yes`（模型据此读了 4 张帧、也照抄了 T2 的告知），
#   跑到出草稿时同一运行的判定却变成 `[AJ] grade tier=T1 allow_read_image=no`（`seen=yes`）
#   ⇒ 模型收尾时对用户说「这次的档位没给读图许可」（**许可信号自相矛盾**）。
# 根因＝**自污染**：`--grade` 与每次 `aj_run.py` 都往历史表记一笔 ⇒ 同一个运行的**后半段读到了
#   自己前半段刚写下的那条** ⇒ `seen=True` ⇒ T2 降一级。历史表里那条签名的 5 次计数**全部**
#   来自这同一个运行（逐次对上：2 次 `--grade` + 3 次 `aj_run`）—— 这就是实证。
#
# ⇒ 修法（「一次运行只认一个最终档」）：
#   · 需求期 `--grade`：按**历史**算最终档（历史里只有**别的**运行的战果），算完把结论**冻结**
#     （`aj-grade-freeze.json`）；⛔ 它**不再写历史** —— 那只是「问级别」，不是「做完了一件事」；
#   · 执行期 `aj_run.py`：**只读冻结**（签名一致就直接用它的 tier/allow/announce，不再重算）⇒
#     同一运行的所有落点（`[GRADE]` 行 / `[AJ] grade` 行 / 告知文案）必然是同一份结论；
#     ⛔ 顺手把「若重算会得到什么」报成一条 warn（`grade-frozen-drift`）—— 只报不用、可复核；
#   · 历史**只在执行期记、且每一代冻结只记一次**（冻结里的 `recorded` 位）⇒ 运行自己写下的那条
#     永远影响不到这个运行，只会影响**下一个**运行（那正是 §5.4「用得越久越快」的本意）。
GRADE_FREEZE_NAME = "aj-grade-freeze.json"
GRADE_FREEZE_REQUEST_KEEP = 120   # 模型复述 `request` 只留前若干字符（可读）；权威原话 `request_host` 不截断


def grade_freeze_path(facts_path) -> str:
    """冻结文件与事实/历史**同级**（同一可写目录），⛔ 不写 resources。"""
    if not facts_path:
        return ""
    return str(Path(facts_path).with_name(GRADE_FREEZE_NAME))


# ⭐ §23.156（L5-①）：**调用方意图监听**的产物 `aj-intent.json`（与事实同级）。
#   `src/main/intent-watch.ts` 每 2 s 看一眼会话日志里最后一条**真人**消息，原子写这个文件；
#   执行器在"冻结档里没有权威原话"时拿它顶上 ⇒ 轮次判据不再依赖**模型复述**（§23.128 F11 的病根）。
#   ⛔ 读不到就返回 `{}`（⛔ 不猜、⛔ 不抛）：这个文件是"锦上添花"，缺了照旧走旧路径。
INTENT_NAME = "aj-intent.json"


def intent_path(facts_path) -> str:
    if not facts_path:
        return ""
    return str(Path(facts_path).with_name(INTENT_NAME))


def intent_request(facts_path) -> dict:
    """读调用方登记的**用户原话** ⇒ `{text, at, hash}`；没有/坏了 ⇒ `{}`。"""
    p = intent_path(facts_path)
    if not p or not Path(p).is_file():
        return {}
    try:
        data = json.loads(Path(p).read_text(encoding="utf-8-sig"))
    except Exception:                                             # noqa: BLE001
        return {}
    if not isinstance(data, dict):
        return {}
    text = str(data.get("text") or "").strip()
    if not text:
        return {}
    return {"text": text, "at": data.get("at"), "hash": str(data.get("hash") or "")}


def load_freeze(path) -> dict:
    """读冻结；读不到/坏了 ⇒ 空表（**绝不抛**：它只决定「要不要用上一份结论」）。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:                                       # noqa: BLE001
        return {}


def materials_fp(materials: "list[dict] | None") -> str:
    """素材帧指纹（素材路径 + 关键帧清单）—— 判定冻结档里的素材批次是否过期。

    ⭐ 2026-11-06 真机：初次出片后再补扫/加素材，`signature` 的 `clips` 是个**区间**
       （如 6-10）⇒ 新增素材未必改签名 ⇒ 旧 `granted` 被一直沿用 ⇒ 新素材的帧读不了 ✗。
       指纹只看"素材有哪些、各自的帧有哪些" ⇒ 任一变化就重发一批 ✓。
    """
    rows = []
    for m in (materials or []):
        if not isinstance(m, dict):
            continue
        rows.append([str(m.get("path") or m.get("name") or ""),
                     [str(x) for x in (m.get("keyframes") or [])]])
    try:
        return hashlib.sha1(json.dumps(rows, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
    except Exception:                                           # noqa: BLE001
        return ""


def freeze_grants(freeze: "dict | None") -> "list[str]":
    """冻结档里**全部可读**路径 = `granted`（素材批次，≤20）＋ `granted_extra`（样片补充，≤12）。

    ⭐ 2026-11-06：样片开场帧不再挤占素材的 20 张（真机：出片后才扫样片 ⇒ 旧清单已满 ⇒
       样片帧一条都进不来 ⇒ 模型按 `[SAMPLE]` 读图全被工具层拒绝 ✗）。两段分开存 ✓。
    `granted_extra` 是**后加键**：旧冻结档没有它 ⇒ 按空表读（向后兼容 ✓）。
    """
    fz = freeze if isinstance(freeze, dict) else {}
    out = []
    for key in ("granted", "granted_extra"):
        for x in (fz.get(key) or []):
            s = str(x)
            if s and s not in out:
                out.append(s)
    return out


def save_freeze(path, grade: dict, request: str = "", recorded: bool = False,
                materials: "list[dict] | None" = None,
                granted_union: "list[str] | None" = None,
                allows: "list[str] | None" = None,
                request_host: str = "", sample_frames: "list[dict] | None" = None,
                priority: "list[str] | None" = None) -> bool:
    """把这一代冻结结论落盘（原子替换）。**失败静默**（分级绝不能拖垮一次剪辑任务）。

    ⭐ §23.119：`materials` 给出来时**同时冻结「这一轮发给模型的关键帧清单」**（`granted`，素材 ≤20）
    ⇒ 事后可以拿它稽核"模型有没有读清单外的帧"（`scripts/audit-read-image.mjs` ✓）。
    ⚠️ 不给 `materials` ⇒ **不写**这两个键（⛔ 不许把"不知道"写成"一条都没发"）。

    ⭐ §23.128（F12，2026-10-26 真机用例 6/7）：`allows` 记**这一轮按了哪些"放行"**（`allow_*`）✓。
    起因：模型可以靠 `--allow-*` 把一条失败的检查按住 ✓，然后汇报"All checks pass" ✗ ——
    而冻结里**一个字都没留** ✗（键只有 `allow_read_image`）⇒ 事后**查不出来** ✗，判据也就白报了 ✓。
    ⚠️ 与上面同一个口径：不给 `allows` ⇒ **不写**这个键 ✓；给 `[]` 就是"这一轮什么都没放行" ✓（这是已知 ✓）。
    """
    if not path or not isinstance(grade, dict) or not grade:
        return False
    try:
        import time
        target = Path(path)
        # ⭐ §23.143：不给 `request_host` ⇒ 沿用盘上那份 ✓（同轮二次写冻结不再把它抹掉 ✓）
        _keep_host = str(request_host or "").strip()
        if not _keep_host:
            try:
                _keep_host = str((json.loads(target.read_text(encoding="utf-8-sig")) or {})
                                 .get("request_host") or "").strip()
            except Exception:                                   # noqa: BLE001
                _keep_host = ""
        # ⭐ next35（2026-11-06）：档位/读图许可已取消 ⇒ 冻结档**只留轮次与清单**
        #    （signature / request / request_host / frozen_ms / recorded / granted /
        #      granted_extra / materials_fp / allows）。
        #    ⛔ 不再写 tier / allow_read_image / seen / announce / reasons（旧档缺这些键按缺省读）。
        payload = {
            "signature": grade.get("signature") or "",
            "request": str(request or "")[:GRADE_FREEZE_REQUEST_KEEP],
            # ⭐ §23.142（二轮核查 P0-1）：**权威原话** —— 需求期 `--grade` 收到的就是用户原话 ✓，
            #    执行期拿它算轮次指纹 ✓（脚本里的 `AJ_REQUEST` 是模型**复述** ✗ 且常常忘了更新 ✗）。
            # ⭐ §23.143（第十三轮真机 ✗）：**同一轮里会写两次冻结核** —— `--grade` 那次带着
            #    `request_host` ✓，执行期 `_grade` 那次又会重写一遍 ✓ 而它拿不到原话 ✗
            #    ⇒ **把 request_host 覆盖没了** ✗（真机 `aj-grade-freeze.json` 的 `request_host`
            #    是 `null` ✓ 而 `request` 还是原话 ⇒ 就是这个覆盖 ✓）。
            #    ⇒ 不给 `request_host` 时**沿用盘上已有的** ✓（自愈 ✓ 一处修掉所有调用点 ✓）。
            **({"request_host": str(_keep_host)} if _keep_host else {}),
            "frozen_ms": int(time.time() * 1000),
            "recorded": bool(recorded),
        }
        if materials is not None:
            # ⭐ §23.125（P8-B）：**已经发出去的帧不许被"重算"抹掉** ✓ —— 点播帧（`aj_probe --frames-at`）
            #    不在素材的 `keyframes` 里 ⇒ 若这里从零重算，它们会消失 ⇒ 事后稽核会把它当成
            #    "读了清单外的帧" ✗（假越界）。同代（签名一致）**且素材帧没变** ⇒ 盘上那份
            #    `granted` **继续有效** ✓，并且**先从预算里扣掉**（点播的优先 ✓），剩下的预算才用来补发。
            # ⭐ 2026-11-06 真机：初次出片后再补扫/加素材 ⇒ 必须**重发一批**（旧格式的 20 张里
            #    根本没有新素材的帧）；判据用 `materials_fp`（signature 的 clips 只是区间，抓不到）。
            prev = load_freeze(path)
            same_gen = (bool(prev)
                        and str(prev.get("signature") or "") == str(grade.get("signature") or ""))
            _fp = materials_fp(materials)
            facts_changed = bool(same_gen and _fp and prev.get("materials_fp")
                                 and str(prev.get("materials_fp")) != _fp)
            keep = [str(x) for x in (prev.get("granted") or [])] if (
                same_gen and not facts_changed
                and int(prev.get("grant_v") or 1) == GRANT_ALLOC_VERSION) else []
            payload["grant_v"] = GRANT_ALLOC_VERSION
            # ⭐ 2026-11-06：**样片开场帧单独一段**（`granted_extra`）—— 不再挤占素材 20 张预算。
            #    真机：出片后才扫样片 ⇒ 旧 `granted` 已满 ⇒ 原来这里算出 0 张 ⇒ `[SAMPLE]` 说
            #    "可直接 read_image"、工具层却全拒 ✗。样片是调用方自己的感知产物、≤12 张，单独发 ✓。
            _sample = [str(f.get("path")) for f in (sample_frames or [])
                       if isinstance(f, dict) and f.get("path")][:SAMPLE_OPEN_MAX_READ]
            if sample_frames is not None:
                payload["granted_extra"] = list(dict.fromkeys(_sample))
            computed = [str(f.get("path")) for f in
                        granted_frames(materials, limit=max(0, READ_FRAMES - len(keep)),
                                       sample_frames=None,
                                       priority=(priority if priority is not None
                                                 else named_materials(_keep_host or request,
                                                                      materials)))]
            payload["granted"] = list(dict.fromkeys(computed + keep))[:READ_FRAMES]
            if _fp:
                payload["materials_fp"] = _fp
        elif sample_frames is None:
            # ⭐ 2026-11-06：点播（`--frames-at`）这类**不带 facts** 的写回不许把样片补充清单抹掉
            #    （与 `request_host` 同一个"不给就沿用"口径 ✓）。
            _prev_extra = [str(x) for x in ((load_freeze(path) or {}).get("granted_extra") or [])]
            if _prev_extra:
                payload["granted_extra"] = _prev_extra
        # ⭐ §23.125（P8-B）：**点播帧并集** —— 点播支路（`aj_probe --frames-at`）只能这样写回清单 ✓
        #    （⛔ 不另写一套 JSON 格式 ✗）。`granted_union` **以调用方算好的并集为准**（调用方负责
        #    保持顺序与守住上限 ✓）；同时补 `budget`（点播路径拿不到 `materials` ✓）。
        if granted_union is not None:
            payload["granted"] = list(dict.fromkeys(str(x) for x in granted_union))[:READ_FRAMES]
            # 点播写回带的是盘上那份清单 ⇒ 版本也必须原样带过去（⛔ 别把它升成 v2 冒充重新配给）
            if "grant_v" not in payload:
                payload["grant_v"] = int((load_freeze(path) or {}).get("grant_v") or 1)
        # ⭐ §23.128（F12）：**这一轮按了哪些放行** —— 按了不算错（放行本身就是设计里的出口 ✓），
        #    ⛔ 但**不许不记** ✗：记下来，事后才判得了"它是真达标，还是把判据按住了" ✓。
        if allows is not None:
            payload["allows"] = sorted({str(x) for x in allows if x})
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        # ⛔ AJ 自有 JSON（冻结）⇒ 带 BOM（同上：PS 5.1 无 -Encoding 时按 ANSI 读）
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8-sig")
        import os
        os.replace(tmp, target)
        return True
    except Exception:                                       # noqa: BLE001
        return False


def resolve_grade(materials: "list[dict] | None", text: str = "", target_seconds=None,
                  history: "dict | None" = None, freeze: "dict | None" = None,
                  role: str = "run") -> dict:
    """⭐ **一次运行只认一个最终档**（`role="query"` 需求期 / `role="run"` 执行期）。

    `role="run"` 且冻结的**签名一致** ⇒ 直接用冻结的 tier/allow/announce（运行内不可能漂移）；
    同时把「重算会得到什么」放进 `drift` 供调用方报一条 warn（⛔ 只报不用）。
    签名不一致（素材形态变了 / 换了需求类型）⇒ 当作新的一代，照常重算。
    """
    computed = grade_overall(materials, text, target_seconds, history=history)
    frozen = freeze if isinstance(freeze, dict) else {}
    if role != "run" or not frozen.get("signature") or frozen.get("signature") != computed.get("signature"):
        computed["frozen"] = False
        return computed
    out = dict(computed)
    out["tier"] = frozen.get("tier") or computed.get("tier")
    out["allow_read_image"] = bool(frozen.get("allow_read_image"))
    out["seen"] = bool(frozen.get("seen"))
    out["announce"] = frozen.get("announce") or computed.get("announce")
    out["reasons"] = list(frozen.get("reasons") or computed.get("reasons") or [])
    out["reuse_scope"] = reuse_scope(out["tier"])
    out["frozen"] = True
    def _pa(g) -> str:
        return f"{g.get('tier')}/{'yes' if g.get('allow_read_image') else 'no'}"
    if _pa(out) != _pa(computed):
        out["drift"] = (f"冻结 {_pa(out)} ≠ 重算 {_pa(computed)}"
                        f"（重算差异来自**本运行自己刚写下的历史**）⇒ 本运行按冻结值执行，"
                        f"该差异只影响下一个运行")
    return out


def grade_report(grade: dict, materials: "list[dict] | None" = None) -> "list[str]":
    """把分级结论渲染成给模型看的行（ASCII 前缀，⛔ 不用 emoji：GBK 控制台会炸）。

    ⭐ 2026-10-22（§23.100）：**许可必须无歧义** —— `allow_read_image=yes|no` 后面直接接
    「因此你可以/不可以调 read_image」；并标出这一份是**冻结值**（`frozen=yes`）还是刚算出来的。
    """
    mat, req = grade.get("material") or {}, grade.get("request") or {}
    lines = [
        f"[GRADE] tier={grade.get('tier')} allow_read_image="
        f"{'yes' if grade.get('allow_read_image') else 'no'} "
        f"frozen={'yes' if grade.get('frozen') else 'no'} "
        f"clips={mat.get('clips')} seconds={mat.get('seconds')} conflicts={mat.get('conflicts')}"
        f"({mat.get('conflict_detail')}) ratio={grade.get('ratio')} seen={grade.get('seen')}",
        f"[GRADE] 判定依据（**本运行唯一**：下面的告知、执行器的 [AJ] grade、读图许可都是这一份）："
        f"{'；'.join(grade.get('reasons') or [])}",
        f"[GRADE] 告知用户（照抄，数字来自实测信号）：{grade.get('announce')}",
    ]
    if grade.get("allow_read_image"):
        frames = reading_frames(materials, limit=int(grade.get("max_frames") or READ_IMAGE_BUDGET),
                                hook_first=bool(req.get("content_hits")))
        declared = sum(len(m.get("keyframes") or []) for m in (materials or []) if isinstance(m, dict))
        head = "[GRADE] allow_read_image=yes ⇒ 你**可以**调 read_image（本运行唯一许可）"
        if frames:
            # ⭐ 2026-11-02 真机（运动会 vlog 轮）：`frames[:4]` 只列前 4 条、文案却说 8 张 ✗
            #    ⇒ 模型拿到的是**残缺清单**。上限本就是 8（reading_frames 的 limit），全列不超长。
            shown = "；".join(
                f"{f['material']}@{f['at']}s {f['path']}" if f.get("at") is not None
                else f"{f['material']} {f['path']}" for f in frames)
            lines.append(f"{head}；该看的关键帧 {len(frames)} 张（感知层 V2 抽好的，⛔ 不用自己抽；"
                         f"**每条都逐个校验过「现在还在盘上」**）：{shown}")
            # ⭐ §23.119：**清单外一律不许读** —— 说清"还有多少张没发"，并点名禁止按命名猜路径。
            #    真机实测（13 次读图 / 2 次清单外 ✗）就是靠 `<时刻>.jpg` 的命名规律猜出来的。
            withheld = withheld_frames(materials, frames)
            if withheld:
                lines.append(
                    f"[GRADE] ⛔ 清单外**一律不许读**：盘上还有 {withheld} 张关键帧**没发给你**"
                    f"（本运行上限 {frame_budget(True)} 张，发满即止）⇒ 它们不在你的许可内："
                    f"⛔ 不许照 `<时刻>.jpg` 的命名规律去猜路径、⛔ 不许列目录（ls/dir）找帧、"
                    f"⛔ 不许用别的时间点自己拼路径；需要更多就如实说"
                    f"「这一批只给了 {len(frames)} 张」并把已发的看完就收手")
        elif declared:
            # ⭐ §23.101：事实里记得有路径、但文件现在都不在（换 home / 被清理 / 手工删过）
            # ⇒ **明确降级**，⛔ 绝不把死链路径塞给模型。
            lines.append(f"{head}；⚠️ 本运行**没有可用关键帧**（事实里记了 {declared} 条路径，"
                         f"但文件现在都不在盘上 ⇒ 调用方一条都不给）⇒ 画面类问题"
                         f"（画面里是什么/有没有人）只能如实说看不到，⛔ 不许凭 motion/色调信号猜；"
                         f"要拿到帧就重跑一次感知（探针会重抽）")
        else:
            lines.append(f"{head}；关键帧 0 张（本条素材没有关键帧字段 —— 素材可能是图片/音频，"
                         "或探针抽帧失败 ⇒ 如实说明看不到画面内容，⛔ 不许猜）")
    else:
        lines.append("[GRADE] allow_read_image=no ⇒ ⛔ 你**一次都不许**调 read_image（本运行唯一许可，"
                     "T0/T1）⇒ 内容类问题（画面里是什么/有没有人）只能如实说看不到，"
                     "⛔ 不许凭 motion/色调信号猜；要升级就把用户原话原样交给调用方判")
        # ⭐ §23.119 硬拦（代码 ✓，不只是提示）：执行器按这一份许可**裁掉注入副本里的帧路径**
        #    ⇒ 脚本里 `AJ_FACTS[...]["keyframes"]` 为空、连路径都拿不到。
        lines.append("[GRADE] 本运行盘上的关键帧路径**一条都不会注入**给你（执行器侧已按许可裁剪 ⇒ "
                     "脚本里 `AJ_FACTS[...]` 里 `keyframes` 与 `keyframe_times` **两个键一起摘掉**、"
                     "连时刻都看不到）⇒ ⛔ 不许列目录找帧、⛔ 不许照命名规律猜路径")
    lines.append("[GRADE] 缓存复用边界：" + "；".join(grade.get("reuse_scope") or []))
    return lines


def input_report(grade: dict, text: str = "", materials: "list[dict] | None" = None,
                 sample_frames: "list[dict] | None" = None) -> "list[str]":
    """next35 的 `[INPUT]` 行：**只报输入事实，不报档位/许可/预算档位**。

    - 第一行：用户原话摘要 + signature + 素材/冲突/取舍 + seen；
    - 第二行：本轮读图清单张数（素材 ≤20 ＋ 样片 ≤12，两段分开、互不挤占）；
    - 第三行：清单相对名 + 帧根（模型据此拼绝对路径；⛔ 不列目录、不按命名猜）。
    """
    mat = grade.get("material") or {}
    granted = granted_frames(materials, limit=READ_FRAMES, sample_frames=sample_frames,
                             priority=named_materials(text, materials))
    sample_n = sum(1 for f in granted if isinstance(f, dict) and f.get("sample"))
    mat_n = len(granted) - sample_n
    lines = [
        f"[INPUT] request={request_brief(text)} signature={grade.get('signature') or ''} "
        f"clips={mat.get('clips')} conflicts={mat.get('conflicts')} "
        f"ratio={grade.get('ratio')} seen={'yes' if grade.get('seen') else 'no'}",
        f"[INPUT] frames={len(granted)}（素材 {mat_n} + 样片 {sample_n}；"
        f"预算 {READ_FRAMES} 素材 + ≤{SAMPLE_OPEN_MAX_READ} 样片）",
    ]
    if granted:
        root = ""
        rels = []
        for f in granted:
            p = str(f.get("path") or "")
            if not p:
                continue
            if not root:
                root = str(Path(p).parent.parent)
            rels.append((f"{f.get('material') or '?'}@{f.get('at')}s"
                         if f.get("at") is not None else
                         f"{f.get('material') or '?'} {Path(p).name}"))
        lines.append(f"[INPUT] 本轮唯一可读清单：{'；'.join(rels)} ｜ 帧根={root}")
    else:
        lines.append("[INPUT] ⚠️ 本轮没有可用关键帧 ⇒ 画面类问题只能如实说看不到，⛔ 不许猜、"
                     "⛔ 不许照 `<时刻>.jpg` 拼路径")
    return lines


def templates_line(templates_dir, sample_name: str = "", limit: int = 3) -> str:
    """⭐ §23.155（L4）：公共模板目录里**模型自己的 `.py` 模板** → 一行（空串 = 不显示）。

    解决的问题（真机口径）：模型的脚本模板存在公共模板目录 ✓，下一轮它**忘了自己写过** ✗
    ⇒ 每轮从头写一遍（同一套 `MATERIALS` 字典重写十几分钟 ✓）。
    这一行给它三个信息就够：**叫什么** ✓ **跟这轮的样片对不对得上** ✓ **多久以前的** ✓。
    ⛔ 只列最新的 ≤`limit` 个 ✓ ⛔ 不给内容 ✗ ⛔ 读不出目录 ⇒ 空串（不报错、不刷屏）。
    """
    try:
        if not templates_dir:
            return ""
        root = Path(str(templates_dir))
        if not root.is_dir():
            return ""
        now = time.time()
        rows = []
        for f in root.glob("*.py"):
            # 2026-10-31 真机：模型把导出/探针脚本写成 `_dump.py` 放在这里 ⇒ 它进了模板候选，
            # 下一轮"能改就先改"会指向一个不建草稿的脚本。`_` 开头一律当临时件，不参与推荐。
            if f.name.startswith("_"):
                continue
            try:
                st = f.stat()
            except OSError:
                continue
            age_d = (now - st.st_mtime) / 86400.0
            age = ("今天" if age_d < 1 else ("%d天前" % age_d))
            tag = "-"
            if sample_name:
                try:
                    txt = f.read_text(encoding="utf-8-sig", errors="replace")
                except OSError:
                    txt = ""
                tag = "match" if str(sample_name) in txt else "mismatch"
            rows.append((st.st_mtime, f"{f.name}（样片={tag}, {age}）"))
        if not rows:
            return ""
        rows.sort(key=lambda x: -x[0])
        head = ("｜".join(name for _t, name in rows[:max(1, int(limit))]))
        more = f"等 {len(rows)} 个" if len(rows) > max(1, int(limit)) else ""
        return (f"{head}{(' ' + more) if more else ''} ⇒ **能改就先改**（⛔ 别每轮从零写；"
                f"样片=mismatch 表示那份脚本里没提这轮的样片名 ⇒ 改它或另存一份）")
    except Exception:                                             # noqa: BLE001
        return ""


# ── 调用方侧**资源分叉**（BGM）与品类轴（与已退役的规划产物无关）──────────────────
PLAN_QUESTIONS_MAX = 2                                # ⛔ 硬上限：一轮最多 2 条（代码强制 ✓ 不靠提示词 ✓）
PLAN_BGM_WORDS = ("bgm", "配乐", "背景音乐", "加音乐", "音乐")   # 需求"点了音乐"的词面（只做词面 ✓）

# ⭐ 2026-11-02（§5）：**品类轴**（第四根轴）—— 定**骨架与 P0**（`references/categories.md`）。
#   与"类型/情绪族/钩子档"正交（分工见 references/genres.md）：调用方按触发词判 ✓ 无命中=通用 ✓ ⛔ 不追问 ✓。
#   触发词可能与钩子档重叠（「日常」两轴都吃）⇒ 各判各的、⛔ 不许互相顶替 ✗。
CATEGORY_TRIGGERS = {
    "口播": ("口播",),
    "宣传片": ("宣传片", "企业", "品牌片"),
    "广告片": ("产品广告", "产品片"),
    "纪录片": ("纪录片", "专题片"),
    "vlog": ("vlog", "旅行", "日常"),
    "亲子": ("亲子", "宝宝", "成长"),
    "婚礼": ("婚礼", "结婚"),
    "带货": ("带货", "种草"),
    "获客": ("获客", "留资"),
    "游戏": ("游戏", "高光"),
}
# 重点层/简化层 = 合集 3.2.1 矩阵**折叠**（某层子行 √ 过半 → 重点；— 过半 → 简化；其余常规不列。
#   子行口径：L1=2、L2=3、L3=4、L4=3、L5=2、L6/L7=1 行）—— 规则与逐项来源都写在 categories.md 维护节 ✓。
CATEGORY_META = {
    "口播":   {"focus": ["L1", "L2", "L6", "L7"], "light": []},
    "宣传片": {"focus": ["L1", "L2", "L3", "L4", "L5", "L7"], "light": []},
    "广告片": {"focus": ["L1", "L2", "L3", "L4", "L6", "L7"], "light": []},
    "纪录片": {"focus": ["L2", "L3", "L4", "L5", "L7"], "light": ["L6"]},
    "vlog":   {"focus": ["L5"], "light": []},
    "亲子":   {"focus": ["L5"], "light": ["L6"]},
    "婚礼":   {"focus": ["L2", "L3", "L4", "L5"], "light": ["L6", "L7"]},
    "带货":   {"focus": ["L1", "L2", "L4", "L5", "L6", "L7"], "light": []},
    "获客":   {"focus": ["L1", "L2", "L4", "L5", "L6", "L7"], "light": []},
    "游戏":   {"focus": ["L2", "L3", "L4"], "light": []},
}

def plan_category(text: str) -> dict:
    """用户原话 → **品类**（10 类触发词；命中取**最高票**，并列 → 通用）。零 token、必然生效 ✓。

    ⛔ 一档都没命中 ⇒ `category=""`（**通用路径** ✓）—— 与分级器同一个
       "**宁可未分类，不可错分类**"纪律 ✓；⛔ **绝不为此问用户** ✓（原话里没有线索就说通用 ✓）。
    ⛔ 与钩子档**正交**：触发词可重叠（「日常」两轴都吃）⇒ 各判各的、⛔ 不许互相顶替 ✗。
    ⭐ 返回的 `focus`/`light`（重点层/简化层）来自 `CATEGORY_META` —— 只作一行提示与
       只作提示，⛔ 不参与任何判定 ✗。
    """
    low = str(text or "").lower()
    votes: "dict[str, list]" = {}
    for name, words in CATEGORY_TRIGGERS.items():
        hit = [w for w in words if w in low]
        if hit:
            votes[name] = hit
    if not low.strip() or not votes:
        return {"category": "", "focus": [], "light": [], "evidence": []}
    best = max(len(v) for v in votes.values())
    tops = [n for n, v in votes.items() if len(v) == best]
    if len(tops) != 1:
        return {"category": "", "focus": [], "light": [],
                "evidence": [f"品类触发词并列（{'、'.join(sorted(tops))}）⇒ 走通用"]}
    name = tops[0]
    meta = CATEGORY_META.get(name, {})
    return {"category": name,
            "focus": list(meta.get("focus") or []),
            "light": list(meta.get("light") or []),
            "evidence": [f"原话命中「{name}」：{'、'.join(votes[name])}"]}


def _bgm_songs(facts) -> "list[dict]":
    """事实里的本机 BGM 曲目（`local_bgm.songs` ✓ 只有带 `audio` 的才算 ✓）。

    ⚠️ 真机（2026-11-07）缓存歌的 `name` 可能是 `null`（只有 `audio` 绝对路径）——
       这种条目也要能按**音频文件名**被 spec 引用，否则 `bgm.mode=local` 永远判"不在曲库"。
       返回**副本**（不污染事实对象）。
    """
    bgm = (facts or {}).get("local_bgm") if isinstance(facts, dict) else None
    out = []
    for raw in ((bgm or {}).get("songs") or []):
        if not isinstance(raw, dict) or not raw.get("audio"):
            continue
        song = dict(raw)
        audio = str(song.get("audio") or "")
        base = audio.replace("\\", "/").rsplit("/", 1)[-1]
        if not str(song.get("name") or "").strip():
            song["name"] = base
        out.append(song)
    return out


def spec_bgm_grids(facts, spec) -> "tuple[dict, list]":
    """spec 声明的 BGM → 拍点网格（`[AJ] beats` 提示行用；⛔ 不判、⛔ 不改 rc）。

    ⭐ 2026-11-11 真机：提示行原来汇总「所有素材音频 + 本机缓存歌」并按**拍点最多**挑一条
    ⇒ spec 用素材自带音乐（视频音轨）时，展示的是**另一条音轨**的相位/周期，而卡点检查按
    spec 源素材的 onset 判 ⇒ 模型照提示排刀、第一轮必偏（实测 8/19 刀 >150ms，白跑 2 轮）。
    ⇒ spec 写了 BGM 就**只展示它**（相位/周期/尾巴同源）；没写才回退旧汇总。

    返回 `({键: beats 字典}, 额外伪素材)`；拿不到 = `({}, [])`（调用方回退）。
    """
    g = spec.get("globals") if isinstance(spec, dict) else None
    bgm = (g or {}).get("bgm") if isinstance(g, dict) else None
    if not isinstance(bgm, dict):
        return {}, []
    mode = str(bgm.get("mode") or "").strip().lower()
    fname = str(bgm.get("file") or "").strip()
    if not fname:
        return {}, []
    mats = [m for m in (facts or {}).get("materials") or [] if isinstance(m, dict)]
    if mode == "material":
        want = fname.replace("\\", "/").rsplit("/", 1)[-1].lower()
        for m in mats:
            names = {str(m.get("name") or "").strip().lower(),
                     Path(str(m.get("path") or "")).name.lower()}
            if want not in names:
                continue
            b = m.get("beats")
            if not isinstance(b, dict) or not _onsets_of(b):
                return {}, []
            name = str(m.get("name") or Path(str(m.get("path") or "")).name)
            return ({name: b}, [{"name": name, "duration": int(m.get("duration") or 0)}])
        return {}, []
    if mode == "local":
        want = fname.replace("\\", "/").rsplit("/", 1)[-1].lower()
        for song in _bgm_songs(facts):
            audio = str(song.get("audio") or "")
            base = audio.replace("\\", "/").rsplit("/", 1)[-1]
            keys = {str(song.get("name") or "").strip().lower(), base.lower(),
                    base.rsplit(".", 1)[0].lower() if "." in base else ""}
            keys.discard("")
            if want not in keys and fname.lower() not in keys:
                continue
            xs = sorted({round(float(x) / 1000.0, 4)
                         for x in (song.get("beat_times_ms") or [])
                         if isinstance(x, (int, float))})
            if len(xs) < 2:
                return {}, []
            dur = float(song.get("duration_s") or 0)
            key = f"本机缓存BGM({base})"
            return ({key: {"onsets": xs, "covered_s": dur, "source": "local_bgm"}},
                    [{"name": key, "duration": int(dur * 1_000_000)}])
        return {}, []
    return {}, []


def _bgm_named(request: str, names: "list[str]") -> "tuple[list[str], list[str]]":
    """需求**点名**的音乐 ⇒ `(wanted, available)`。只认两种**词面**证据 ✓：
    ① `《…》` 里的书名号 ✓；② 与某首歌名**互为子串** ✓。

    ⛔ **不做语义猜测** ✗（"起风了"这种没戴书名号的歌名，词面上与普通词组无法区分 ⇒ 不猜 ✗）。
    ⚠️ 两个返回值必须分开 ✓：**点名了**（用户提了要求 ✓）与**点名的那首本机有**（要求能满足 ✓）
       是两件事 —— 混成一个，就会把"点了名但本机没有"（该问 ✓）误判成"没点名"（不该问 ✗）。
    ⚠️ `只说「加音乐/配乐」不算点名` ✓ ⇒ 本机有歌时**不该**报"对不上" ✗（那是把"用户没提要求"
       误判成"用户的要求落空了" ✗ ⇒ 白问一条 ✓）。
    """
    import re
    low = str(request or "").lower()
    quoted = [t.strip().lower() for t in re.findall(r"《([^》]{1,30})》", str(request or ""))]
    quoted = [t for t in quoted if t]
    in_text = [n for n in names if len(n) >= 2 and n in low]
    wanted, available = [], []
    for t in quoted + in_text:
        if t not in wanted:
            wanted.append(t)
    for t in wanted:
        if any(t == n or (len(n) >= 2 and n in t) or (len(t) >= 2 and t in n) for n in names):
            available.append(t)
    return wanted, available


def plan_questions(request: str, facts=None, materials=None, limit: int = PLAN_QUESTIONS_MAX) -> "list[dict]":
    """调用方**只标出"值得问用户的分叉"**（≤`PLAN_QUESTIONS_MAX` 条 ✓ 每条**自带默认值** ✓）。

    ⭐ 分工：调用方**判得出**的分叉由调用方标 ✓（机器判得了就别让人猜 ✓）；**审美取向**由模型自己决定
       （⛔ 调用方不替模型编审美问题 ✗）。
    ⛔ **一律不进这个表** ✗：画幅 / 平台 / 节奏 / 技术选型（§1.3：阻塞式结构选择题不得复活 ✓）。
    ⛔ 任何一条都**带默认值** ⇒ 用户不回答也**照出片** ✓（"问"永不等于"卡住" ✓）。
    """
    out = []
    if materials is None and isinstance(facts, dict):
        materials = facts.get("materials")          # ⭐ 素材也可以从事实里取（调用方不用记两件事 ✓）
    songs = _bgm_songs(facts)
    low = str(request or "").lower()
    names = [str(s.get("name") or "").strip().lower() for s in songs]
    names = [n for n in names if len(n) >= 2]
    wanted, available = _bgm_named(request, names)
    if wanted and not available:
        # ⭐ §23.155（L4）：**点名了又没有替代 ⇒ must_ask**（这一条不问，出片必然不是用户要的）；
        #    本机有歌可挑/可以不出音乐 ⇒ 只是 assume（不问、按默认出片、收尾说一句）。
        out.append({"q": f"BGM：你点的「{'、'.join(wanted[:2])}」本机没有"
                         f"（本机 {len(songs)} 首{'可挑' if songs else '，一首都没有'}）",
                    "kind": "assume" if songs else "must_ask",
                    "default": ("用最接近的一首并说明换了什么 ✓ 或先出一版不铺音乐 ✓"
                                if songs else "先出一版（不铺音乐，用素材自带声音）✓ 你把音乐丢给我我再铺上去")})
    elif any(w in low for w in PLAN_BGM_WORDS) and not songs:
        out.append({"q": "BGM：本机没发现已下载好的音乐（需求里要了音乐）",
                    "kind": "assume",
                    "default": "先出一版（不铺音乐，用素材自带声音）✓ 你把音乐丢给我我再铺上去"})
    elif songs and not any(w in low for w in PLAN_BGM_WORDS) and \
            not [m for m in (materials or []) if isinstance(m, dict) and m.get("kind") == "audio"]:
        # ⭐ §23.209：原话**没提音乐** + 素材夹**没有音频素材** + 本机**有缓存歌** ⇒
        #    ⛔ 不许静默选缓存歌当 BGM ✗（用户没要、也没同意 ⇒ 可能选到他不要的歌）——
        #    先出一版不铺音乐、**收尾问一句**要不要铺（assume ✓ 不阻塞、照出片）。
        out.append({"q": "BGM：你这次没说要音乐、素材里也没有音频（本机有缓存歌可挑）",
                    "kind": "assume",
                    "default": "先出一版不铺音乐 ✓ 收尾说「没铺音乐，要的话我再铺本机缓存歌」✓"})
    try:
        # ⚠️ 这里**不能**拿 `classify_genre` 的结论当判据：它在"素材冲突"时按纪律返回**未分类** ✗
        #    （宁可未分类 ✓）⇒ 那正是"值得问"的情形，却被它藏起来了 ✗。所以照它同样的两步自己走一遍 ✓
        #    （同一批词表 ✓ 同一个 `_genre_material_state` ✓ ⇒ ⛔ 不是第二套分类器 ✗）。
        hits = {g: [w for w in ws if w in low] for g, ws in GENRE_TRIGGERS.items()}
        hits = {g: ws for g, ws in hits.items() if ws}
        if len(hits) == 1:
            g = sorted(hits)[0]
            state, note = _genre_material_state(g, materials)
            if state == "conflict":
                out.append({"q": f"素材与「{g}」冲突：{note} ⇒ 要不要换做法？",
                            # 素材硬冲突时**不问也能出一版**（通用路径就是默认值）⇒ assume
                            "kind": "assume",
                            "default": f"先按通用路径出一版（不硬做「{g}」）✓"})
    except Exception:                                            # noqa: BLE001
        pass                                                     # 分叉标不出来 ⇒ 少一条，⛔ 绝不拖失败 ✗
    return out[:max(0, int(limit))]


# ⭐ §23.128（F12）：放行项的**日志用中文名** —— ⛔ 不许把 `allow_*` 原样打进日志 ✗。
#   实测教训（就在这一轮的全量回归里 ✓）：`[AJ] waiver … allow_genre_silence …` 那一串**含有**
#   `genre_silence` ✓ ⇒ 把另一个用例「口播静音豁免」的**禁止项**撞了出来 ✗（它正是用 "genre_silence"
#   判「那条 warn 有没有出现」✓）⇒ 一条本来正确的日志，把一个本来正确的判据判成了失败 ✗。
#   ⇒ 日志里的词是**共享命名空间** ✓：换个不会撞的词 ✓（模型看中文名更省事 ✓，原名继续记在冻结里 ✓）。
WAIVER_LABELS = {
    "allow_beat_sync": "拍点对齐",
    "allow_tail_gap": "片尾空隙",
    "allow_pacing": "节奏",
    "allow_duration_miss": "时长不符",
    "allow_av_gap": "音视频长度",
    "allow_aspect_mix": "画幅混用",
    "allow_genre_pacing": "类型节奏",
    "allow_genre_silence": "类型静音",
    # ⭐ 2026-11-16 真机（next68 自拟关键词轮）：这两项原来没标签 ⇒ 日志退化成「1 项」✗
    #    ⇒ 模型只能猜，把 `allow_subtitle_sync` 汇报成了「节奏慢档」（那是 advisory，不是放行）✗。
    "allow_speech_sync": "口播切点",
    "allow_subtitle_sync": "字幕同步",
}


def waiver_label(flag: str) -> str:
    """放行项的**日志用名** ✓。⛔ 未知项 ⇒ **""**（日志里就不写它的名字 ✓）。

    宁可日志里少说一个名字 ✓，也不许让一个日志词去撞**别人判据里禁止的字符串** ✗ ——
    名字本身不是信息量所在 ✓（"有检查被放行、必须写明是哪一项"才是 ✓）；原名照样记进冻结的
    `allows` ✓（那才是权威记录 ✓，而且冻结不会被别的判据当文本扫 ✓）。
    """
    return WAIVER_LABELS.get(str(flag or ""), "")


def film_summary(content) -> str:
    """`[AJ] film …` 那一行的**值**：把**交付实体的实际读数**摆到台面上 ✓。读不出来 ⇒ **""**。

    ⭐ §23.128（F10，2026-10-26 真机用例 6/7）：模型**收尾汇报凭记忆** ✗ —— 它自己的脚本里写着
    `TOTAL_DUR = 15.00` ✓、交付的草稿实测 **15.000s** ✓，而它对外说「**20 秒**」✗；同一轮还说
    「切点卡在鼓点网格上」✗，而调用方的判据是 **6/9 个切点超 150ms** ✗。
    ⇒ 把实体读数放在它**收尾一定会读到**的地方 ✓，它抄这一行就不会说错 ✓（零 token ✓）。
    ⛔ 读不出来 ⇒ 空串（⛔ 不打印空行 ✗，更不许拿脚本里的常量代替实体 ✗）。

    ⭐ 2026-11-01（对标 auto-editor 的 `--preview`）：加了**最短/中位/最长**三个段落读数。
    起因是口播轮：交付的草稿是 **1 段 / 161.28s**（等于一刀没剪），而旧行只有
    `段=1 均=161.280s` —— 数字都在，**没有对照**就看不出来 ⇒ 它照旧收尾汇报"剪好了"。
    ⛔ 不加"删除率"：`AJ_FACTS.total_seconds` 是**全部素材**（含 BGM/图片）之和，
       而素材可以被重复取用 ⇒ 那个比率既不真也不可比（宁可少一个数，也不给一个说不清的数）。
    """
    if not isinstance(content, dict) or not content:
        return ""
    try:
        st = _draft_stats(content)
    except Exception:                                       # noqa: BLE001
        return ""
    if not st:
        return ""
    clips = int(st.get("clips") or 0)
    main_n = len(_draft_main_video_segments(content))
    seg_label = f"段={clips}"
    if 0 < main_n < clips:
        seg_label += f"（主轨 {main_n}+叠加 {clips - main_n}）"
    parts = [f"duration={float(st.get('sec') or 0):.3f}s",
             seg_label,
             f"均={float(st.get('avg') or 0):.3f}s"]
    durs = list(st.get("shot_durs") or [])
    if durs:
        parts += [f"最短={min(durs):.3f}s",
                  f"中位={float(_pacing_median(durs) or 0):.3f}s",
                  f"最长={max(durs):.3f}s"]
    parts.append(f"转场={int(st.get('transitions') or 0)}")
    canvas = content.get("canvas_config") or {}
    if canvas.get("width") and canvas.get("height"):
        parts.append(f"画布={canvas.get('width')}x{canvas.get('height')}")
    return " ".join(parts)


def draft_profile(content, beats=None) -> dict:
    """§5 工作 6（2026-11-02）：**draft 质量画像**（零渲染 —— 只读落盘 draft_content.json + BGM 事实）。

    建议型读数（⛔ 不进判据、不影响 rc）—— 把"剪得怎么样"的**实体读数**摆在收尾那行上：
      · `sec`/`clips`/`avg`/`shortest`/`median`/`longest`：与 `film_summary` **同一 `_draft_stats` 源**；
      · `beat_align`：切点-节拍对齐率 —— 与**样片画像 ④ 同一口径**（裸 `onsets`、同一 `_onsets_of`
        来源、同一 `BEAT_SYNC_TOLERANCE_US` 容差、覆盖窗口外的切点不判）；
        ⚠️ **与 `json_beat_sync` 不是同一口径**：那条自 §23.146 起把网格扩成「拍 ∪ 半拍」
        （`beat_period/2`）且容忍 `BEAT_SYNC_MAX_BAD`（≤2 刀偏也 ok）⇒ 比这里**宽得多**。
        同一份草稿上 quality 率可能低于 `assert_beat_sync` 的判定，两者不一致**不是矛盾**：
        这里量「离裸鼓点多近」，那里判「是否卡在鼓点（含半拍）」——⛔ 不要为拉高本读数改掉半拍切法 ✗。
        `rate_half`/`aligned_half`：同一份切点按「拍 ∪ 半拍」网格的**附加读数**（只报不判）；
      · `diversity`：镜头多样性 = 去重素材数 / 段数（越低越像重复镜头糊弄）；
      · `fx_per_clip`：每段**真特效+转场**密度 —— ⛔ 不含 `type=="filter"` 的滤镜副本
        （库会给每段落一份滤镜材质；算进去会变成"1 个滤镜 = 满片特效"✗，2026-11-07 真机）；
        （偏高 = 全片同一个动画的"无记忆点"风险，现有 pacing_dense warn 已管阈值）；
      · `text_n` / `hook_text`：文字条数 + "开头 3s 内有没有字"（钩子层）。
    读不出/算不出 ⇒ 空 dict（调用方一个字不说 ✓ 判据不得比现实更严 ✓ 绝不抛 ✓）。
    """
    if not isinstance(content, dict) or not content:
        return {}
    try:
        st = _draft_stats(content)
        if not st or not st.get("clips"):
            return {}
        durs = list(st.get("shot_durs") or [])
        out = {"sec": round(float(st.get("sec") or 0), 2),
               "clips": int(st.get("clips") or 0),
               "avg": round(float(st.get("avg") or 0), 2),
               "shortest": (round(float(min(durs)), 2) if durs else None),
               "median": (round(float(_pacing_median(durs) or 0), 2) if durs else None),
               "longest": (round(float(max(durs)), 2) if durs else None)}
        # ── 切点-节拍对齐率（与样片画像 ④ 同款口径，见 §5 设计）──
        tol_ms = BEAT_SYNC_TOLERANCE_US // 1000
        onsets, covered = [], 0.0
        for _k, xs in (beats or {}).items():
            _xs = _onsets_of(xs)
            if len(_xs) > len(onsets):
                onsets, covered = _xs, _covered_of(xs)
        judged = [t for t in (st.get("cut_starts") or []) if not (covered and t > covered + 0.05)]
        if len(onsets) >= 2 and judged:
            # 与 `json_beat_sync` 同源取整（:2132 也是 round(…, 4)）⇒ 两处的"同一个 onset"逐位相同
            onsets = sorted({round(float(o), 4) for o in onsets})
            tol_s = tol_ms / 1000.0
            bad = [t for t in judged if min(abs(t - o) for o in onsets) > tol_s]
            out["beat_align"] = {"rate": round(1.0 - len(bad) / len(judged), 3),
                                 "aligned": len(judged) - len(bad),
                                 "count": len(judged), "tolerance_ms": tol_ms}
            # ⭐ 与 `json_beat_sync` 同源的「拍 ∪ 半拍」网格（更宽）⇒ **只报不判**：
            #    让两套口径的差异**可见**（否则 57% 与 status=ok 看起来互相打脸）。
            grid = _beat_grid(onsets)
            bad_half = [t for t in judged if min(abs(t - g) for g in grid) > tol_s]
            out["beat_align"]["rate_half"] = round(1.0 - len(bad_half) / len(judged), 3)
            out["beat_align"]["aligned_half"] = len(judged) - len(bad_half)
        # ── 镜头多样性：去重素材数 / 段数 ──
        vids = [v for v in ((content.get("materials") or {}).get("videos") or [])
                if isinstance(v, dict)]
        uniq = {_path_key(str(v.get("path") or v.get("id") or "?")) for v in vids}
        out["diversity"] = round(len(uniq) / st["clips"], 3) if st["clips"] else None
        # ── 每段变化点（转场 + 真特效）──
        # ⛔ 不能直接拿 `_pacing_stats["effects"]`：pyJianYingDraft 会给**每个片段**落一份
        #    `type=="filter"` 滤镜到 `materials.effects` ⇒ 13 段 = 13 条 ⇒ 全片 1 个滤镜也会被
        #    算成「特效密度 1.08 个/段」（2026-11-07 真机：实际只有 1 个转场、0 个特效 ✗）。
        #    `json_pacing` 那条密度**要**算滤镜（它是"变化点"）⇒ 这里只排除 `type==filter` 的副本。
        ps = _pacing_stats(content)
        fx = 0
        for _k, _items in ((content.get("materials") or {}) or {}).items():
            if "effect" not in str(_k).lower() or not isinstance(_items, list):
                continue
            for _m in _items:
                if isinstance(_m, dict) and str(_m.get("type") or "") == "filter":
                    continue
                fx += 1
        out["fx_per_clip"] = (round((ps["transitions"] + fx) / st["clips"], 2)
                              if st["clips"] else None)
        # ── 转场种类（2026-11-13 #1）：用户反馈"转场只会用特定几种" ⇒ 把种类数摆出来，
        #    模型自己能看见"全片 8 刀都是叠化"。⛔ 只报不判（不设配额，见审美红线）。
        kinds = []
        for _m in ((content.get("materials") or {}).get("transitions") or []):
            if isinstance(_m, dict):
                _n = str(_m.get("name") or "").strip()
                if _n and _n not in kinds:
                    kinds.append(_n)
        out["tr_kinds"] = kinds
        out["tr_cuts"] = int(ps.get("transitions") or 0)
        # ── 文字条数 / 开头 3s 内有没有字 ──
        mats = content.get("materials") or {}
        _texts = mats.get("texts")
        out["text_n"] = len(_texts) if isinstance(_texts, list) else 0
        hook_text = False
        for _name, track in _iter_tracks(content):
            if (track or {}).get("type") != "text":
                continue
            for seg in (track or {}).get("segments") or []:
                tr = (seg or {}).get("target_timerange") or {}
                stt = tr.get("start")
                if isinstance(stt, (int, float)) and float(stt) / 1e6 < 3.0:
                    hook_text = True
                    break
            if hook_text:
                break
        out["hook_text"] = hook_text
        return out
    except Exception:                                           # noqa: BLE001
        return {}


def quality_line(p) -> str:
    """`[AJ] quality` 那一行的**值**（§5 工作 6，建议型）。算不出的项**如实省略**；
    全空 ⇒ 空串（⛔ 不打印空行）。"""
    if not isinstance(p, dict) or not p:
        return ""
    parts = []
    ba = p.get("beat_align")
    if isinstance(ba, dict) and ba.get("count"):
        _msg = (f"切点对齐 {round(float(ba['rate']) * 100)}%"
                f"（{ba['aligned']}/{ba['count']} 刀 ≤{ba['tolerance_ms']}ms，裸 onset）")
        # 含半拍网格是超集 ⇒ rate_half ≥ rate；只有两数**不等**时才显示（省行长、只在有信息时出现）
        if ba.get("rate_half") is not None and ba.get("rate_half") != ba.get("rate"):
            _msg += (f"｜含半拍 {round(float(ba['rate_half']) * 100)}%"
                     f"（{ba['aligned_half']}/{ba['count']}）")
        parts.append(_msg)
    if p.get("diversity") is not None:
        parts.append(f"镜头多样性 {p['diversity']:.2f}（去重素材/段数）")
    if p.get("fx_per_clip") is not None:
        parts.append(f"特效密度 {p['fx_per_clip']} 个/段")
    if p.get("tr_kinds"):
        parts.append(f"转场 {len(p['tr_kinds'])} 种"
                     + (f"（{p['tr_cuts']} 刀）" if p.get("tr_cuts") else ""))
    if p.get("text_n"):
        parts.append(f"文字 {p['text_n']} 条（开头 3s 内：{'有' if p.get('hook_text') else '无'}）")
    if not parts:
        return ""
    return "｜".join(parts) + "（建议型读数：⛔ 不进判据、不影响 rc）"


def motion_line(content) -> str:
    """`[AJ] motion` 那一行的值：草稿**实际落下的** 滤镜/特效/动画/转场名字。

    起因（2026-11-06 真机）：收尾汇报说「暖光晕特效」，草稿里实际是「复古甜心」——
    模型凭记忆改叫法 ⇒ 用户按名字在剪映里找不到。名字只该来自落盘 JSON。
    字段路径同 `TONE_MATERIAL_SOURCES`（§23.48 实测）：滤镜在 `materials.effects`
    （`type=="filter"`）、特效在 `materials.video_effects`、动画名在
    `material_animations[].animations[].name`、转场在 `materials.transitions`。
    去重保序、每类最多 8 个（超出 `…(+N)`）；全空/读不出 ⇒ 空串（⛔ 不打印空行）。
    """
    if not isinstance(content, dict) or not content:
        return ""
    try:
        mats = content.get("materials") or {}
        filters, effects, anims, trans = [], [], [], {}

        def _add(lst, name):
            n = str(name or "").strip()
            if n and n not in lst:
                lst.append(n)

        for m in (mats.get("filters") or []):
            if isinstance(m, dict):
                _add(filters, m.get("name"))
        for m in (mats.get("effects") or []):
            if not isinstance(m, dict):
                continue
            # 滤镜与文字特效共用 `effects` 键 ⇒ 按 type 分开（⛔ 不按名字猜）
            if str(m.get("type") or "") == "filter":
                _add(filters, m.get("name"))
            elif str(m.get("type") or "") == "video_effect":
                _add(effects, m.get("name"))
        for m in (mats.get("video_effects") or []):
            if isinstance(m, dict):
                _add(effects, m.get("name"))
        for m in (mats.get("material_animations") or []):
            if not isinstance(m, dict):
                continue
            for a in (m.get("animations") or []):
                if isinstance(a, dict):
                    _add(anims, a.get("name"))
        for m in (mats.get("transitions") or []):
            if isinstance(m, dict) and m.get("name"):
                n = str(m["name"])
                trans[n] = int(trans.get(n) or 0) + 1

        def _fmt(lst):
            if not lst:
                return "-"
            head = "、".join(lst[:8])
            return head + (f"…(+{len(lst) - 8})" if len(lst) > 8 else "")

        def _tfmt(d):
            if not d:
                return "-"
            items = list(d.items())
            head = "、".join(f"{n}×{c}" if c > 1 else n for n, c in items[:8])
            return head + (f"…(+{len(items) - 8})" if len(items) > 8 else "")

        if not (filters or effects or anims or trans):
            return ""
        return (f"滤镜={_fmt(filters)}；特效={_fmt(effects)}；"
                f"动画={_fmt(anims)}；转场={_tfmt(trans)}（实际落盘名）")
    except Exception:                                       # noqa: BLE001
        return ""


# ── ⭐ 2026-11-01（对标 erduo 的依赖闭包 hash / `reused`）：**"这次产出和上次一样"判定** ──
# 真机病根（口播轮 404s / 103 calls）：同一个收尾脚本**连续成功跑了 4 次**。
#   `run=#3` / `run=#4` 早就打出来了 —— 模型看见了也不当回事 ⇒ 病根不是"看不见"，是
#   **看见了没有后果**。对治不是再打一行计数（那只会更长 ✗），而是让重复产生**不同的结果**。
# 做法：把草稿的**形状指纹**落盘（与事实同级），与上一次完全一致时打一条 warn。
# ⛔ 只警告、⛔ 不进 `ALL_CHECKS`、⛔ 不影响 rc（与 `run=#N` 同一纪律：模型不能拿它当 KPI）。
LAST_FILM_NAME = "aj-last-film.json"


def last_film_path(facts_path) -> str:
    """`aj-last-film.json` 的路径（与事实/冻结同级 ✓，⛔ 不写 resources）。"""
    return str(Path(facts_path).with_name(LAST_FILM_NAME)) if facts_path else ""


def draft_fingerprint(content) -> str:
    """草稿的**形状指纹**：画布 ＋ 每轨（类型/名字）＋ 每段（落点/源区间/素材/音量/裁剪/引用物）⇒ sha1 前 12 位。

    ⛔ 为什么**不含 `material_id` 与任何 uuid**：重跑同名草稿会重新分配 id
       （`DraftFolder.create_draft` 每次新建对象）⇒ 指纹一跑就变、永远判不出"一样"（等于没做）。
    ⛔ 为什么**含音量/裁剪/引用物内容**（滤镜名+强度、淡入淡出、转场名、速度）：
       2026-11-07 真机：只把 BGM 0.60→0.70、原声 0.12→0.10、淡出 1.5→2.0s ⇒ 形状没变
       ⇒ 被误喊「这次运行没有改变任何东西」（`noop=2`）✗。警告只是建议，但误报会让模型学会无视它。
       引用物按**内容**比、不按 id 比（id 同样会重分配）✓。
    ⛔ 为什么用 `_path_key` 而不是原始路径：同一素材在不同轮可能写成不同大小写/斜杠形态。
    ⛔ 读不出来 ⇒ 空串（调用方一个字都不说，⛔ 不猜 ✓）。
    """
    if not isinstance(content, dict) or not content:
        return ""
    try:
        paths = _material_path_by_id(content)
        texts = {}
        mat_by_key = {}
        for key, items in (content.get("materials") or {}).items():
            if not isinstance(items, list):
                continue
            for m in items:
                if isinstance(m, dict) and m.get("id"):
                    mat_by_key[m["id"]] = (str(key), m)

        def _fnum(v, default=0.0) -> float:
            if isinstance(v, bool) or v is None:
                return default
            try:
                return round(float(v), 3)
            except (TypeError, ValueError):
                return default

        def _ref_sig(rid) -> list:
            key, m = mat_by_key.get(rid, ("", {}))
            if key in ("effects", "filters"):
                return [key, str(m.get("name") or ""), _fnum(m.get("value"))]
            if key == "audio_fades":
                return [key, int(m.get("fade_in_duration") or 0),
                        int(m.get("fade_out_duration") or 0)]
            if key == "transitions":
                return [key, str(m.get("name") or ""), int(m.get("duration") or 0)]
            if key == "speeds":
                return [key, _fnum(m.get("speed"), 1.0)]
            return [key]

        for m in ((content.get("materials") or {}).get("texts") or []):
            if isinstance(m, dict) and m.get("id"):
                texts[m["id"]] = str(m.get("content") or "")
        canvas = content.get("canvas_config") or {}
        rows = [["canvas", canvas.get("width"), canvas.get("height")]]
        for name, track in _iter_tracks(content):
            if not isinstance(track, dict):
                continue
            segs = []
            for seg in track.get("segments") or []:
                if not isinstance(seg, dict):
                    continue
                tr = seg.get("target_timerange") or {}
                src = seg.get("source_timerange") or {}
                clip = seg.get("clip") or {}
                scale = clip.get("scale") or {}
                tf = clip.get("transform") or {}
                mid = seg.get("material_id")
                refs = [_ref_sig(r) for r in (seg.get("extra_material_refs") or [])]
                segs.append([int(tr.get("start") or 0), int(tr.get("duration") or 0),
                             int(src.get("start") or 0), int(src.get("duration") or 0),
                             paths.get(mid) or texts.get(mid) or "",
                             _fnum(seg.get("volume")),
                             _fnum(seg.get("speed"), 1.0),
                             [_fnum(scale.get("x"), 1.0), _fnum(scale.get("y"), 1.0),
                              _fnum(tf.get("x")), _fnum(tf.get("y")),
                              _fnum(clip.get("rotation")), _fnum(clip.get("alpha"), 1.0)],
                             sorted(refs, key=lambda r: (r[0], str(r[1:])))])
            rows.append([str(track.get("type") or ""), str(name or ""), segs])
        raw = json.dumps(rows, ensure_ascii=False)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]
    except Exception:                                       # noqa: BLE001
        return ""


def note_last_film(facts_path, fingerprint: str, round_id: str = "") -> dict:
    """记录本次指纹并与上一次比：`{"same", "fp", "round", "prev_round"}`；读不到/写不了 ⇒ `{}`。

    `same` 的口径：与上一次落盘的指纹**一致**就累加（第一次记 1）；形状一变**归零重记**
    ⇒ 正常迭代永远不会被它点名（⛔ 它只针对"原地重跑"）。

    ⚠️ `same` 是**跨轮**的（文件只有一份）⇒ 调用方必须靠 `round`/`prev_round` 判措辞：
    两轮相同说「和上一轮一样」，同轮相同才说「本轮连续第 N 次」。
    2026-11-01 真机 T3 的漏报就是"只按本轮次数卡"造成的 ✗（新的一轮第一次跑来得正好是 `same=2`）。
    """
    if not facts_path or not fingerprint:
        return {}
    prev = {}
    try:
        prev = json.loads(Path(last_film_path(facts_path)).read_text(encoding="utf-8-sig"))
        if not isinstance(prev, dict):
            prev = {}
    except Exception:                                       # noqa: BLE001
        prev = {}
    prev_round = str(prev.get("round") or "")
    same = (int(prev.get("same") or 0) + 1) if prev.get("fp") == fingerprint else 1
    try:
        import os
        target = Path(last_film_path(facts_path))
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        state = {"fp": fingerprint, "same": same}
        if round_id:
            state["round"] = str(round_id)
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8-sig")
        os.replace(tmp, target)
    except Exception:                                       # noqa: BLE001
        pass
    return {"same": same, "fp": fingerprint, "round": str(round_id or ""), "prev_round": prev_round}


def speech_totals(materials) -> dict:
    """口播的**汇总键**（L1 欠账，AJ-OPEN-ITEMS #57）：`speech_minutes` / `speech_material_count`。

    为什么要有：摘要行是**直接扫 materials** 算的，脚本/规划要拿「一共几分钟口播」
    只能自己遍历全部素材（零 token 通道的意义就没了）⇒ 汇总一次放进事实顶层。

    口径：只数 `speech.has_speech` 的素材；秒数取 `speech_s` 之和；分钟保留 2 位。
    ⛔ 一条口播都没有 ⇒ 返回 `{}`（调用方**删键**，而不是写 0）—— 与 `local_bgm` / `sample`
    同一口径：字段缺席即事实，⛔ 不写"看起来有值"的空壳（本项目招牌失败模式）。
    """
    voiced = 0
    seconds = 0.0
    for m in (materials or []):
        sp = (m or {}).get("speech") or {}
        if sp.get("has_speech"):
            voiced += 1
            seconds += float(sp.get("speech_s") or 0)
    if not voiced:
        return {}
    return {"speech_material_count": voiced, "speech_minutes": round(seconds / 60.0, 2)}


def request_brief(text, limit: int = 40) -> str:
    """把原话压成能塞进一行的**短尾** ✓：短就整句 ✓，长就**头尾都留** ✓、中间省略 ✓。

    ⭐ 头尾都留是刻意的：实测里"原话变没变"的差别常常落在**尾巴**上 ✓
    （用例 6「…前 3 秒放最抓人的那段」→ 用例 7「整片 15 秒，前 3 秒放最抓人的那段」✓）。
    ⛔ 空原话 ⇒ **"-"**（⛔ 不写空串 ✗：一行里空着看不出是"没有原话"还是"没读出来" ✓）。
    """
    s = " ".join(str(text or "").split())
    if not s:
        return "-"
    if len(s) <= limit:
        return s
    half = max(4, (limit - 1) // 2)
    return s[:half] + "…" + s[-half:]


def request_control_char_note(req) -> str:
    """⭐ §23.140：`AJ_REQUEST` 里出现**控制字符** ⇒ 回一句可执行的修法 ✓（空串 = 没问题 ✓）。

    ⭐ 真机证据（2026-10-27 第十一轮 ✓）：权威原话（冻结档）里是
      `用 D:\\x07ssets 的素材做一个快闪卡点混剪，音乐用 music.wav`
    ⇒ ⭐ 模型在脚本顶层写 `AJ_REQUEST = "用 D:\\assets ..."` **没加 `r` 前缀** ✗
      ⇒ Python 把 `\\a` 转义成 **BEL(0x07)** ✓ ⇒ 调用方拿到的是**坏路径** ✗
      （Windows 路径里 `\\a \\b \\f \\n \\t \\v` 全都会中招 ✓）。

    ⛔ 这里**不替它猜**着把 0x07 还原成 `\\a` ✗（那是猜 ✗ —— 也可能是它真的想写控制符 ✓）；
      ⇒ 只**如实报告** + 给出**唯一正确修法**（`r"..."`）✓ —— 这就是「报错即指令」✓。
    """
    s = str(req or "")
    bad = sorted({ch for ch in s if ord(ch) < 0x20 or ord(ch) == 0x7F})
    if not bad:
        return ""
    names = "、".join("0x%02X" % ord(ch) for ch in bad)
    shown = "".join(ch if ord(ch) >= 0x20 else "\\x%02X" % ord(ch) for ch in s)[:80]
    return ("AJ_REQUEST 里有**控制字符**（%s）⇒ Python 把你写的路径吃了 ✗ "
            "（`\"D:\\assets\"` 里的 `\\a` 是转义符 ⇒ 变成 BEL ✗）。实际收到：%r "
            "⇒ **修法**：路径一律写 **raw string**：`AJ_REQUEST = r\"用 D:\\assets 的素材…\"` ✓"
            % (names, shown))


def request_round_id(request) -> str:
    """本轮需求指纹（8 位）：no-op 计数与「是不是同一轮」的唯一判据（空白折叠 ＋ 120 字截断后哈希）。"""
    s = " ".join(str(request or "").split())[:GRADE_FREEZE_REQUEST_KEEP]
    if not s:
        return ""
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:8]


# P1 新契约：spec 产物（纯函数；本阶段只提供能力，不接线、不改旧行为）
#   · 设计：docs/planning-refactor-20261107/AJ-规划层重构-详细设计-20261107.md §6/§7
#   · 产物：aj-proposal.md（人读）＋ aj-spec.json（机器读），与 aj-facts.json 同级
#   · 纪律：不设覆盖率/评分；不因“没写”失败；只拦技术错误与用户明确要求
# ══════════════════════════════════════════════════════════════════════════════

SPEC_VERSION = 1
SPEC_NAME = "aj-spec.json"
PROPOSAL_NAME = "aj-proposal.md"

# 违禁手法（与 SKILL / semantic-tags 同一张名单）：spec 预检只按名字命中，不猜语义
_FORBIDDEN_NAMES = frozenset({"闪白", "爆闪", "抖动", "震动", "放大镜"})
_BGM_MODES = ("none", "local", "material")
_HARD_CUT_NAMES = frozenset({"", "none", "硬切", "cut", "无"})


def spec_path(facts_path) -> str:
    """spec 与事实**同级**（同一可写目录），不写 resources。

    ⭐ 2026-11-07 真机：模型把 `aj-spec.json` 写在自己的工作目录（素材夹）⇒ 事实同级找不到
    ⇒ 每轮都 `spec-missing`、custom 门永远过不去 ✗。⇒ 同级不存在时再认 **cwd** 里那份（只认
    已存在的文件）；两处都没有时返回事实同级路径（warn 里据此给出"期望写在哪"）。
    """
    if not facts_path:
        return ""
    near = Path(facts_path).with_name(SPEC_NAME)
    if near.is_file():
        return str(near)
    alt = Path.cwd() / SPEC_NAME
    if alt.is_file():
        return str(alt)
    return str(near)


INTENT_NAME = "aj-intent.json"


def _stamp(t: float) -> str:
    return time.strftime("%F %T", time.localtime(t)) if t > 0 else "缺失"


def intent_record(facts_path) -> "dict | None":
    """调用方写的 `aj-intent.json`：最后一条**真人**消息 ＋ `at`（调用方登记时刻，毫秒）。

    来源是 `src/main/intent-watch.ts` —— 主进程从会话日志里抄 `type=user/message`、
    `source.kind=user` 的事件，300 ms 轮询、变了才原子写。模型写不出这个时间戳。
    """
    if not facts_path:
        return None
    p = Path(facts_path).with_name(INTENT_NAME)
    try:
        rec = json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception:                                        # noqa: BLE001
        return None
    if not isinstance(rec, dict):
        return None
    try:
        at = float(rec.get("at") or 0)
    except (TypeError, ValueError):
        return None
    if at <= 0:
        return None
    rec["_at_s"] = at / 1000.0
    return rec


def plan_appeared(path) -> "tuple[float, str]":
    """方案文件的**出现时间** = max(mtime, ctime)。

    Windows 的 `st_ctime` 是创建时间 ⇒ 把 mtime 回填成昨天也没用（ctime 仍是今天）。
    只有「就地覆盖一个更早创建的老文件」能绕开，所以提示面明令：⛔ 确认后不许再改 proposal。
    """
    try:
        st = os.stat(path)
    except (OSError, TypeError):
        return 0.0, ""
    return max(st.st_mtime, getattr(st, "st_ctime", st.st_mtime)), str(path)


def facts_workspace_verdict(facts, cwd: str, facts_path: str = "") -> "tuple[str, str]":
    """事实属于哪个素材夹 vs **当前会话工作区**（pwsh 的默认 workdir = 会话工作区）。

    返回 `(verdict, 证据句)`，verdict ∈ `ok` / `mismatch` / `unknown`。

    ⭐ 2026-11-12 并发：`aj-facts.json` 是**全应用一份**（见 `AJ_FACTS` 的注入），而会话可以
    同时绑不同素材夹 ⇒ 后写者把事实换成别人的，读取方却毫无察觉。调用方探针的锁只按「素材路径
    集合」分，跨夹不互斥，所以这里给执行器一个**运行前自证**：事实声明的夹和当前工作区
    必须相等或互相包含，否则宁可停下说清楚，也不拿别人的素材往下算。

    `unknown` 的两种情况：旧事实没有 `materials_dir`（存量数据）；会话没绑工作区
    （cwd 就是 harness home）——这两种判不了，调用方只 warn。
    """
    folder = str((facts or {}).get("materials_dir") or "").strip() if isinstance(facts, dict) else ""
    if not folder or not cwd:
        return "unknown", ""

    def _norm(p) -> str:
        try:
            return os.path.normcase(os.path.realpath(str(p))).rstrip("\\/")
        except OSError:
            return os.path.normcase(str(p)).rstrip("\\/")

    a, b = _norm(folder), _norm(cwd)
    if facts_path:
        try:
            if b == _norm(Path(facts_path).parent):
                return "unknown", ""            # 会话没绑工作区 ⇒ cwd 落在 harness home
        except OSError:
            pass
    if a == b or b.startswith(a + os.sep) or a.startswith(b + os.sep):
        return "ok", ""
    # 工作区里一个素材文件都没有 ⇒ 多半是模板/临时目录（模型常把脚本存模板目录并从那里跑）
    # ⇒ 判不了，静默放过；⛔ 不因为"跑脚本的目录不是素材夹"就拦死正常出片。
    if not _dir_has_media(cwd):
        return "unknown", ""
    return "mismatch", (f"事实属于另一个素材夹 {folder}，当前工作区是 {cwd}"
                        f"⇒ 先 `aj_rescan --in \"{cwd}\"` 再跑，或在该素材夹里重跑")


_MEDIA_SUFFIXES = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v",
                   ".jpg", ".jpeg", ".png", ".heic", ".webp",
                   ".wav", ".mp3", ".m4a", ".flac", ".aac", ".ogg"}


def _dir_has_media(path) -> bool:
    """目录顶层有没有素材文件（≤400 条，够用且不拖慢）。"""
    try:
        with os.scandir(str(path)) as it:
            for idx, entry in enumerate(it):
                if idx > 400:
                    break
                try:
                    if entry.is_file() and Path(entry.name).suffix.lower() in _MEDIA_SUFFIXES:
                        return True
                except OSError:
                    continue
    except OSError:
        return False
    return False


def user_confirm_after_plan(facts_path, plan_path, not_before: float = 0.0) -> "tuple[bool, str]":
    """custom 门：调用方登记的**最后一条真人消息**必须晚于方案出现时间。

    这把「用户确认」从**模型自己写的 `review_state`** 移到**调用方写的时钟**上：
    模型能改 spec 的任何字段，⛔ 改不了 `aj-intent.json` 是调用方按会话日志写的。
    `not_before`（可选）抬高下限 —— 执行器刚用 `spec-review-pending` 拦过一次时传那个时刻：
    用户必须在**被拦之后**再说话才算确认，⛔ 不能拿更早的闲聊/催促当授权
    （2026-11-12 真机：模型自己把 approved 填上，用 20 秒前的用户消息蒙混过关）。
    返回 (ok, 证据句)；证据句同时进 warn 和 `[AJ] review` 行。
    """
    appeared, who = plan_appeared(plan_path)
    if appeared <= 0:
        return False, f"找不到方案文件（{plan_path or '未定位'}）⇒ 没有给用户看过的东西"
    floor = max(appeared, float(not_before or 0.0))
    rec = intent_record(facts_path)
    if rec is None:
        return False, ("读不到调用方登记的 aj-intent.json（与 aj-facts.json 同级）"
                       "⇒ 无法证明用户看过方案（若把 AJ_INTENT_WATCH 关了，custom 模式永远无法确认）")
    at = rec["_at_s"]
    if at > floor:
        return True, (f"用户 {_stamp(at)} 在方案 {_stamp(appeared)} 之后说过话"
                      f"（{Path(who).name}）")
    if not_before and not_before > appeared:
        return False, (f"调用方登记的最后一条用户消息 {_stamp(at)} 早于**等待确认的时点**"
                       f" {_stamp(float(not_before))}（{Path(who).name}）"
                       f"⇒ 先让用户看到方案、再等一条新的回话")
    return False, (f"调用方登记的最后一条用户消息 {_stamp(at)} **早于**方案 {_stamp(appeared)}"
                   f"（{Path(who).name}）⇒ approved 是模型自己填的，不是用户给的")


def load_spec(path) -> "tuple[dict | None, str]":
    """读 aj-spec.json：返回 (spec, error)。spec=None 且 error 非空 = 缺失/IO/解析失败。"""
    if not path:
        return None, ""
    p = Path(path)
    if not p.is_file():
        return None, f"spec 文件不存在：{p}"
    try:
        raw = p.read_text(encoding="utf-8-sig")
    except Exception as exc:                                 # noqa: BLE001
        return None, f"读不到 spec 文件 {p}：{type(exc).__name__}: {exc}"
    try:
        spec = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f"spec 不是合法 JSON：{exc}（行 {exc.lineno} 列 {exc.colno}）"
    if not isinstance(spec, dict):
        return None, f"spec 顶层必须是对象，实际是 {type(spec).__name__}"
    return spec, ""


def save_spec(path, spec) -> bool:
    """原子写 spec（utf-8-sig ＋ BOM ＋ os.replace）。"""
    if not path or not isinstance(spec, dict):
        return False
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps(spec, ensure_ascii=False, indent=1), encoding="utf-8-sig")
        import os
        os.replace(tmp, target)
        return True
    except Exception:                                       # noqa: BLE001
        return False


# ── 事实索引与数值工具 ────────────────────────────────────────────────────────

def _spec_number(v) -> "float | None":
    """数字或数字字符串 → float；布尔/其它 → None（⛔ 不把 True 当 1）。"""
    if isinstance(v, bool) or v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _spec_facts_materials(facts) -> "list[dict]":
    return [m for m in ((facts or {}).get("materials") or []) if isinstance(m, dict)]


def _spec_material_index(mats) -> dict:
    """素材名（小写）→ 条目列表。同名多条 ⇒ 不能靠名字唯一定位（预检会报）。"""
    index = {}
    for m in (mats or []):
        name = str(m.get("name") or "").strip()
        if not name:
            p = str(m.get("path") or "").replace("\\", "/")
            name = p.rsplit("/", 1)[-1] if p else ""
        if name:
            index.setdefault(name.lower(), []).append(m)
    return index


def _spec_material_display_name(m) -> str:
    name = str((m or {}).get("name") or "").strip()
    if name:
        return name
    p = str((m or {}).get("path") or "").replace("\\", "/")
    return p.rsplit("/", 1)[-1] if p else "?"


def _spec_material_seconds(m) -> "float | None":
    """素材真实时长（秒）。图片/读不出 ⇒ None：⛔ 不拿 0 当上限（图片入轨长度由脚本自定）。"""
    if str((m or {}).get("kind") or "").lower() == "image":
        return None
    for key in ("duration_s", "duration"):
        v = _spec_number((m or {}).get(key))
        if v is None or v <= 0:
            continue
        return v / 1e6 if key == "duration" else v
    return None


def _spec_shots(spec) -> "tuple[list, list]":
    """返回 ([(下标, shot)], [结构问题])。shots 非数组时只报一条，绝不再往下迭代。"""
    raw = spec.get("shots") if isinstance(spec, dict) else None
    if not isinstance(raw, list) or not raw:
        return [], ["shots 必须是非空数组（至少 1 个镜头）"]
    shots, bad = [], []
    for i, s in enumerate(raw):
        if isinstance(s, dict):
            shots.append((i, s))
        else:
            bad.append(f"shots[{i}] 必须是对象，实际是 {type(s).__name__}")
    return shots, bad


def _spec_canvas(g, problems) -> "tuple[float | None, float | None]":
    canvas = g.get("canvas") if isinstance(g.get("canvas"), dict) else None
    if canvas is None:
        problems.append("globals.canvas 缺失或不是对象（宽/高/fps 都要写）")
        return None, None
    cw = _spec_number(canvas.get("width"))
    ch = _spec_number(canvas.get("height"))
    fps = _spec_number(canvas.get("fps"))
    for label, v in (("width", cw), ("height", ch), ("fps", fps)):
        if v is None or v <= 0:
            problems.append(f"globals.canvas.{label} 必须 > 0，实际 {canvas.get(label)!r}")
    return (cw if cw and cw > 0 else None), (ch if ch and ch > 0 else None)


def _spec_check_window(i, shot, m, problems) -> None:
    si = _spec_number(shot.get("src_in"))
    so = _spec_number(shot.get("src_out"))
    if si is None or so is None:
        problems.append(f"shots[{i}] src_in/src_out 必须是数字秒，实际 {shot.get('src_in')!r} / {shot.get('src_out')!r}")
        return
    if not (0 <= si < so):
        problems.append(f"shots[{i}] 窗口无效：src_in={si:g}s src_out={so:g}s（必须 0 <= in < out）")
        return
    dur = _spec_material_seconds(m)
    if dur is not None and so > dur + 0.01:
        problems.append(f"shots[{i}] src_out={so:.2f}s 超过素材 \"{_spec_material_display_name(m)}\" 的时长 {dur:.2f}s")


def _spec_check_orientation(i, shot, m, cw, ch, problems) -> None:
    mw, mh = _spec_number(m.get("width")), _spec_number(m.get("height"))
    if not (cw and ch and mw and mh):
        return
    if (mw >= mh) == (cw >= ch):
        return
    vis = shot.get("visual") if isinstance(shot.get("visual"), dict) else {}
    scale = _spec_number(vis.get("scale"))
    pos = vis.get("position")
    shifted = isinstance(pos, (list, tuple)) and any(
        abs(_spec_number(p) or 0) > 1e-6 for p in list(pos)[:2])
    if (scale is None or abs(scale - 1.0) <= 1e-6) and not shifted:
        problems.append(
            f"shots[{i}] 素材 \"{_spec_material_display_name(m)}\" 是{'横' if mw >= mh else '竖'}向，"
            f"画布是{'横' if cw >= ch else '竖'}向，但没写裁切/缩放（visual.scale / position）"
            f" -> 换素材，或写清怎么铺满")


def _spec_check_text(i, shot, dur_s, problems) -> None:
    texts = shot.get("text")
    if texts is None:
        return
    if not isinstance(texts, list):
        problems.append(f"shots[{i}].text 必须是数组")
        return
    for j, t in enumerate(texts):
        if not isinstance(t, dict):
            problems.append(f"shots[{i}].text[{j}] 必须是对象")
            continue
        if not str(t.get("content") or "").strip():
            problems.append(f"shots[{i}].text[{j}] content 为空（文字层必须写实际要上的字）")
        ts = _spec_number(t.get("start_s"))
        te = _spec_number(t.get("end_s"))
        if ts is None or te is None:
            problems.append(f"shots[{i}].text[{j}] start_s/end_s 必须是数字秒")
        elif not (0 <= ts < te):
            problems.append(f"shots[{i}].text[{j}] 时间无效：start_s={ts:g} end_s={te:g}（必须 0 <= start < end）")
        elif dur_s and te > dur_s + 0.01:
            problems.append(f"shots[{i}].text[{j}] end_s={te:.2f}s 超过成片时长 {dur_s:.2f}s")


def _spec_check_bgm(g, facts, index, problems) -> None:
    bgm = g.get("bgm")
    if bgm is None:
        return
    if not isinstance(bgm, dict):
        problems.append("globals.bgm 必须是对象（mode/file/in_s/out_s）")
        return
    mode = str(bgm.get("mode") or "").strip().lower()
    fname = str(bgm.get("file") or "").strip()
    in_s = _spec_number(bgm.get("in_s"))
    out_s = _spec_number(bgm.get("out_s"))
    if mode not in _BGM_MODES:
        problems.append(f"globals.bgm.mode={mode!r} 不认识（只能是 none / local / material）")
        return
    limit = None
    if mode == "none":
        if fname:
            problems.append(f"globals.bgm.mode=none 但 file=\"{fname}\" -> 要去掉 file，要么把 mode 改成 local/material")
    elif mode == "local":
        songs = _bgm_songs(facts)
        by_name = {}
        for s in songs:
            audio = str(s.get("audio") or "")
            base = audio.replace("\\", "/").rsplit("/", 1)[-1]
            for key in (str(s.get("name") or "").strip(), base,
                        base.rsplit(".", 1)[0] if "." in base else ""):
                if key:
                    by_name.setdefault(key.lower(), s)
        if not fname:
            problems.append("globals.bgm.mode=local 但 file 为空（必须写本机曲库里的曲名或音频文件名）")
        else:
            # 模型可能写曲名 / 音频文件名（含或不含扩展名）/ 完整路径 ⇒ 一律按 basename 认。
            norm = fname.replace("\\", "/").rsplit("/", 1)[-1].lower()
            hit = by_name.get(norm) or by_name.get(fname.lower())
            if hit is None:
                have = "、".join(str(s.get("name") or s.get("audio") or "") for s in songs[:6]) or "空"
                problems.append(f"globals.bgm.mode=local 但 \"{fname}\" 不在本机曲库（有：{have}）")
            else:
                limit = _spec_number(hit.get("duration_s"))
    else:  # material
        m = (index.get(fname.lower()) or [None])[0] if fname else None
        if not fname:
            problems.append("globals.bgm.mode=material 但 file 为空（写事实里的音频素材名，"
                            "或**带音轨的视频**素材名）")
        elif m is None:
            problems.append(f"globals.bgm.mode=material 但 \"{fname}\" 不在本事实的素材里")
        else:
            kind = str(m.get("kind") or "").lower()
            if kind in ("audio", "music"):
                limit = _spec_material_seconds(m)
            elif kind == "video" and isinstance(m.get("beats"), dict):
                # ⭐ 2026-11-11 真机：素材自带音乐 = 从视频抽音轨。spec 写源视频名（⛔ 不写抽出来的
                #    临时 wav —— 那不是库里的素材）；拍点检查随后按这条素材的 onsets 判。
                limit = _spec_material_seconds(m)
            elif kind == "video":
                problems.append(f"globals.bgm.mode=material 但 \"{fname}\" 没有音轨"
                                f"（预扫描没测到拍点/响度）⇒ 换一条带音轨的素材，或改 mode=none")
            else:
                problems.append(f"globals.bgm.mode=material 但 \"{fname}\" 不是音频素材"
                                f"（kind={m.get('kind')!r}；只支持音频或带音轨的视频）")
    if in_s is not None and in_s < 0:
        problems.append(f"globals.bgm.in_s={in_s:g}s 不能为负")
    if out_s is not None and out_s > 0:
        if in_s is not None and out_s <= in_s:
            problems.append(f"globals.bgm 时间无效：in_s={in_s:g}s out_s={out_s:g}s（必须 in < out）")
        elif limit is not None and out_s > limit + 0.01:
            problems.append(f"globals.bgm.out_s={out_s:.2f}s 超过曲目/素材时长 {limit:.2f}s")


def _spec_check_forbidden(shots, problems) -> None:
    for i, s in shots:
        vis = s.get("visual") if isinstance(s.get("visual"), dict) else {}
        for slot in ("filter", "effect", "animation", "transition_out"):
            v = str(vis.get(slot) or "").strip()
            if not v:
                continue
            hit = next((bad for bad in _FORBIDDEN_NAMES if bad in v), "")
            if hit:
                problems.append(f"shots[{i}].visual.{slot}=\"{v}\" 含违禁手法\"{hit}\""
                                f"（闪白/爆闪/抖动/震动/放大镜不用）")


# ── evidence resolver ─────────────────────────────────────────────────────────

def _spec_walk(root, path: str, label: str) -> "str | None":
    """沿点号路径逐级取值；返回 None=成功，非空字符串=失败原因（带断点与候选键）。"""
    cur = root
    trail = label
    for part in path.split("."):
        m = re.match(r"^(\w+)\[(\d+)\]$", part)
        if m:
            key, i = m.group(1), int(m.group(2))
            trail += "." + key
            nxt = cur.get(key) if isinstance(cur, dict) else None
            if nxt is None:
                avail = "、".join(sorted(cur.keys())[:10]) if isinstance(cur, dict) else type(cur).__name__
                return f"{trail} 不存在（这一级有：{avail}）"
            if not isinstance(nxt, list):
                avail = "、".join(sorted(cur.keys())[:10]) if isinstance(cur, dict) else type(cur).__name__
                return f"{trail} 不是数组（实际 {type(nxt).__name__}；这一级有：{avail}）"
            if i >= len(nxt):
                return (f"{trail}[{i}] 越界（共 {len(nxt)} 项）⇒ 该数组可能为空：先确认非空；"
                        f"没有就换同一级的标量键（如 duration_s/width）或写 `按默认：<类别>`")
            cur = nxt[i]
            trail += f"[{i}]"
        else:
            trail += "." + part
            nxt = cur.get(part) if isinstance(cur, dict) else None
            if nxt is None:
                avail = "、".join(sorted(cur.keys())[:10]) if isinstance(cur, dict) else type(cur).__name__
                return f"{trail} 不存在（这一级有：{avail}）"
            cur = nxt
    return None


def _spec_resolve_token(token: str, mats, sample=None) -> "str | None":
    """解析单个 token。None=通过（含“本轮无样片数据 ⇒ 跳过”）。"""
    m = re.match(r"^m\[(\d+)\]\.(.+)$", token)
    if m:
        idx = int(m.group(1))
        if idx >= len(mats):
            return f"m[{idx}] 越界（事实里共 {len(mats)} 个素材）"
        mat = mats[idx]
        path = m.group(2)
        # ⭐ 2026-11-13：#4 真机（`m[6].visual.*` 两条 FAIL）—— `visual` 只对 **≥5s 的视频**发布
        #   （`CURVE_MIN_SECONDS`）：短于闸门/图片/音频时这一层**本来就不存在**，
        #   旧文案只说"这一级有 duration/width…"，不说为什么 ⇒ 模型照着提示继续猜。
        if path.split(".")[0] == "visual" and not isinstance((mat or {}).get("visual"), dict):
            name = str((mat or {}).get("name") or "").strip()
            kind = str((mat or {}).get("kind") or "").strip()
            dur = (mat or {}).get("duration_s")
            label = f"m[{idx}]" + (f"（{name}）" if name else "")
            if kind and kind != "video":
                return (f"{label} 是 {kind} 素材，没有 `visual` 层（高光/切点只给视频）"
                        f" ⇒ 换 m[{idx}].duration_s / width 等标量，或写 `按默认：<类别>`")
            dur_txt = f"只有 {float(dur):.2f}s" if isinstance(dur, (int, float)) else "时长未知"
            return (f"{label} {dur_txt}（< 5s 闸门）⇒ 事实里不发布 `visual`"
                    f"（高光/切点/pad_s 只给 ≥5s 的视频）⇒ 换 m[{idx}].duration_s / width / brightness，"
                    f"或写 `按默认：<类别>`")
        return _spec_walk(mat, path, f"m[{idx}]")
    if token == "beats" or token.startswith("beats."):
        return ("顶层 beats.* 不存在（AJ_BEATS 是 {素材名: onsets[]}）"
                " -> 节拍写 m[i].beats.onsets[k] 或 m[i].beats.climax_window")
    if token.startswith("sample.transitions.events"):
        return "sample.transitions.events 是计数不是列表（写 sample.transitions.hard_cut_share 等标量）"
    if token.startswith("sample.cuts") or token.startswith("sample.coarse_cuts_s"):
        return "AJ_SAMPLE 没有 cuts 子对象（只有 rhythm.cuts 计数）-> 样片切点时刻不作为 evidence"
    if token.startswith("sample."):
        if sample is None:
            return None          # 本轮没有样片画像：不判（有画像时同一 token 会被复核）
        return _spec_walk(sample, token[len("sample."):], "sample")
    if re.match(r"^open_\d{4}\.jpg$", token):
        if sample is None:
            return None
        frames = [f for f in (sample.get("opening_frames") or []) if isinstance(f, dict)]
        names = [str(f.get("file") or "") for f in frames if str(f.get("file") or "")]
        if not names:
            return "本轮没有样片开场帧（看不了这张图）"
        if token not in names:
            return f"不在开场帧清单里（有：{'、'.join(names[:8])}）"
        return None
    return "不认识的 token 前缀（支持 m[i]. / sample. / open_XXXX.jpg）"


def spec_evidence_check(spec, facts, beats=None, sample=None) -> "list[str]":
    """evidence token 是否可解析；`按默认` 是否注明类别（建议型，P2 接线时若有 beats/sample 会一并复核）。

    `beats` 参数保留给签名兼容：顶层 beats.* 已明确不支持（见 spec-template「不存在的键」）。
    """
    if not isinstance(spec, dict):
        return ["spec 必须是对象"]
    shots = spec.get("shots")
    if not isinstance(shots, list):
        return []
    mats = _spec_facts_materials(facts)
    problems = []
    for si, shot in enumerate(shots):
        if not isinstance(shot, dict):
            continue
        evs = shot.get("evidence")
        if evs is None:
            continue
        if not isinstance(evs, list):
            problems.append(f"shots[{si}].evidence 必须是数组（每项一个 token）")
            continue
        for ei, token in enumerate(evs):
            t = str(token or "").strip()
            if not t:
                continue
            if t.startswith("按默认"):
                if not re.search(r"按默认\s*[：:]\s*\S", t):
                    problems.append(f"shots[{si}].evidence[{ei}] \"{t}\"：\"按默认\" 后面必须带类别"
                                    f"（例：按默认：通用开场）")
                continue
            issue = _spec_resolve_token(t, mats, sample)
            if issue:
                problems.append(f"shots[{si}].evidence[{ei}] \"{t}\"：{issue}")
    return problems


# ── S2 硬检查 ────────────────────────────────────────────────────────────────

_ANIM_ENUM_NAMES = ("IntroType", "OutroType", "GroupAnimationType",
                    "TextIntro", "TextOutro", "TextLoopAnim")


def _enum_owners(lib, name: str, exclude: str) -> "list[str]":
    """这个名字实际属于哪些动画枚举（用来在槽位写错时直接指路）。

    2026-11-13 真机：`visual.anim.group="轻微放大"` —— 它是 IntroType/OutroType 的名字，
    模型自己查了半轮才改对。这里把归属直接说出来，省一轮。
    """
    out = []
    for cls_name in _ANIM_ENUM_NAMES:
        if cls_name == exclude:
            continue
        cls = getattr(lib, cls_name, None)
        if cls is not None and _enum_name_ok(cls, name):
            out.append(cls_name)
    return out


def _spec_check_visual_extras(shots, problems) -> None:
    """新承载位（anim / mask / fade / speed / text.anim）的**技术**校验。

    2026-11-13：这些字段是"规划 → 脚本"的承载位 ⇒ 写错名字会在跑脚本时才 ValueError，
    和 `filter/effect` 的既有口径一致，这里只判**技术可执行性**（⛔ 不是"必须做"的要求门）。
    名字校验一律走枚举自己的 `from_name`（忽略大小写/空格/下划线），拿不到库就整体跳过（fail-open）。
    """
    try:
        import pyJianYingDraft as _lib                            # noqa: PLC0415
    except Exception:                                              # noqa: BLE001
        return
    pairs = (("intro", "IntroType"), ("outro", "OutroType"), ("group", "GroupAnimationType"))
    text_pairs = (("intro", "TextIntro"), ("outro", "TextOutro"), ("loop", "TextLoopAnim"))
    for i, s in shots:
        vis = s.get("visual") if isinstance(s.get("visual"), dict) else {}
        anim = vis.get("anim")
        if anim is not None and not isinstance(anim, dict):
            problems.append(f"shots[{i}].visual.anim 必须是对象"
                            "（{intro,outro,group}）或删掉；旧单值写法用 visual.animation")
        elif isinstance(anim, dict):
            for key, cls_name in pairs:
                v = str(anim.get(key) or "").strip()
                cls = getattr(_lib, cls_name, None)
                if v and cls is not None and not _enum_name_ok(cls, v):
                    owners = _enum_owners(_lib, v, cls_name)
                    why = (f"；它属于 {'、'.join(owners)}（放到对应槽位，或换 {cls_name} 的真实名）"
                           if owners else "（名字要逐字对上，见 enums-quickref）")
                    problems.append(f"shots[{i}].visual.anim.{key}=\"{v}\" 不存在于 {cls_name}{why}")
                bad = next((w for w in _FORBIDDEN_NAMES if w and w in v), "")
                if bad:
                    problems.append(f"shots[{i}].visual.anim.{key}=\"{v}\" 含违禁手法\"{bad}\""
                                    "（闪白/爆闪/抖动/震动/放大镜不用）")
            if anim.get("group") and (anim.get("intro") or anim.get("outro")):
                problems.append(f"shots[{i}].visual.anim 同时写了组合动画与入场/出场"
                                "（库互斥：一个片段只能二选一，否则脚本 ValueError）")
        mask = vis.get("mask")
        if mask is not None and not isinstance(mask, dict):
            problems.append(f"shots[{i}].visual.mask 必须是对象（type/center/size/feather）或删掉")
        elif isinstance(mask, dict):
            mt = str(mask.get("type") or "").strip()
            cls = getattr(_lib, "MaskType", None)
            if not mt:
                problems.append(f"shots[{i}].visual.mask 缺 type（线性/镜面/圆形/矩形/爱心/星形）")
            elif cls is not None and not _enum_name_ok(cls, mt):
                problems.append(f"shots[{i}].visual.mask.type=\"{mt}\" 不是 MaskType 成员"
                                "（线性/镜面/圆形/矩形/爱心/星形）")
            for key in ("center_x", "center_y", "size", "rotation", "feather"):
                v = mask.get(key)
                if v is None:
                    continue
                try:
                    float(v)
                except (TypeError, ValueError):
                    problems.append(f"shots[{i}].visual.mask.{key} 必须是数字，实际 {v!r}")
        fade = vis.get("fade")
        if fade is not None and not isinstance(fade, dict):
            problems.append(f"shots[{i}].visual.fade 必须是对象（in_s/out_s）或删掉")
        elif isinstance(fade, dict):
            for key in ("in_s", "out_s"):
                v = fade.get(key)
                if v is None:
                    continue
                try:
                    if float(v) < 0:
                        problems.append(f"shots[{i}].visual.fade.{key} 不能为负，实际 {v!r}")
                except (TypeError, ValueError):
                    problems.append(f"shots[{i}].visual.fade.{key} 必须是秒数，实际 {v!r}")
        speed = vis.get("speed")
        if speed is not None:
            try:
                if float(speed) <= 0:
                    problems.append(f"shots[{i}].visual.speed 必须 > 0，实际 {speed!r}")
            except (TypeError, ValueError):
                problems.append(f"shots[{i}].visual.speed 必须是数字，实际 {speed!r}")
        for t in (s.get("text") or []):
            if not isinstance(t, dict):
                continue
            ta = t.get("anim")
            if ta is None:
                continue
            if not isinstance(ta, dict):
                problems.append(f"shots[{i}].text[].anim 必须是对象"
                                "（{intro,outro,loop}）或删掉")
                continue
            for key, cls_name in text_pairs:
                v = str(ta.get(key) or "").strip()
                cls = getattr(_lib, cls_name, None)
                if v and cls is not None and not _enum_name_ok(cls, v):
                    owners = _enum_owners(_lib, v, cls_name)
                    why = (f"；它属于 {'、'.join(owners)}（放到对应槽位，或换 {cls_name} 的真实名）"
                           if owners else "（名字要逐字对上，见 enums-quickref）")
                    problems.append(f"shots[{i}].text[].anim.{key}=\"{v}\" 不存在于 {cls_name}{why}")


_PLAN_RETENTION = ("hook", "build", "payoff", "breather", "transition")
_PLAN_MOTION_FN = ("narrative", "rescue", "rhythm", "none")


def _spec_is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _spec_check_planning_meta(g, shots, dur_s, problems) -> None:
    """导演式扩展字段（可选）：只校验已知键的类型/范围。

    ⛔ 不判审美、不要求填满；旧 spec 没有这些键 ⇒ 一个字不说。
    ⛔ 未知键一律忽略（向前兼容）；`layers` 第二阶段只校验已知字段的类型/范围。
    """
    if not isinstance(g, dict):
        return
    shot_ids = {str(s.get("id")) for _, s in shots if s.get("id") is not None}

    def _obj(v, path):
        if v is None:
            return None
        if not isinstance(v, dict):
            problems.append(f"{path} 必须是对象，实际 {type(v).__name__}")
            return None
        return v

    def _strs(v, path):
        if v is None:
            return
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            problems.append(f"{path} 必须是字符串数组，实际 {v!r}")

    director = _obj(g.get("director"), "globals.director")
    if director is not None:
        for key in ("thesis", "audience", "platform", "pov", "tension",
                    "rhythm_contract", "sound_contract", "risk"):
            if key in director and not isinstance(director[key], str):
                problems.append(f"globals.director.{key} 必须是字符串，实际 {director[key]!r}")
        _strs(director.get("anti_patterns"), "globals.director.anti_patterns")
        conf = director.get("confidence")
        if conf is not None and conf not in ("high", "medium", "low"):
            problems.append(f"globals.director.confidence 只能是 high/medium/low，实际 {conf!r}")
        motif = _obj(director.get("motif"), "globals.director.motif")
        if motif is not None:
            if "element" in motif and not isinstance(motif["element"], str):
                problems.append("globals.director.motif.element 必须是字符串")
            rec = motif.get("recurrence")
            _strs(rec, "globals.director.motif.recurrence")
            if isinstance(rec, list):
                bad = [x for x in rec if isinstance(x, str) and x not in shot_ids]
                if bad:
                    problems.append("globals.director.motif.recurrence 引用了不存在的镜头 id："
                                    + "、".join(bad) + "（写成 shots[].id 的字符串）")

    style = _obj(g.get("style"), "globals.style")
    if style is not None:
        for key in ("palette", "typography", "transition_grammar",
                    "motion_grammar", "info_hierarchy"):
            if key in style and not isinstance(style[key], dict):
                problems.append(f"globals.style.{key} 必须是对象，实际 {style[key]!r}")
        ih = style.get("info_hierarchy")
        if isinstance(ih, dict):
            ml = ih.get("max_layers")
            if ml is not None and (not isinstance(ml, int) or isinstance(ml, bool) or ml < 1):
                problems.append(f"globals.style.info_hierarchy.max_layers 必须是 >=1 的整数，实际 {ml!r}")

    opening = _obj(g.get("opening"), "globals.opening")
    if opening is not None:
        for key in ("hook_type", "first_text", "first_sound", "body_transition", "reason"):
            if key in opening and not isinstance(opening[key], str):
                problems.append(f"globals.opening.{key} 必须是字符串，实际 {opening[key]!r}")
        ff = opening.get("first_frame")
        if ff is not None:
            if not isinstance(ff, str):
                problems.append("globals.opening.first_frame 必须是镜头 id 字符串")
            elif ff not in shot_ids:
                problems.append(f"globals.opening.first_frame=\"{ff}\" 不在 shots[].id 里")

    audio = _obj(g.get("audio"), "globals.audio")
    if audio is not None:
        mm = audio.get("music_mode")
        if mm is not None and mm not in _BGM_MODES:
            problems.append(f"globals.audio.music_mode 只能是 none/local/material，实际 {mm!r}")
        curve = audio.get("emotion_curve")
        if curve is not None and not isinstance(curve, list):
            problems.append("globals.audio.emotion_curve 必须是数组")
        elif isinstance(curve, list):
            for k, pt in enumerate(curve):
                if not isinstance(pt, dict):
                    problems.append(f"globals.audio.emotion_curve[{k}] 必须是对象")
                    continue
                ts, lv = pt.get("t_s"), pt.get("level")
                if ts is not None and not _spec_is_num(ts):
                    problems.append(f"globals.audio.emotion_curve[{k}].t_s 必须是秒数")
                elif _spec_is_num(ts) and ts < 0:
                    problems.append(f"globals.audio.emotion_curve[{k}].t_s 不能为负")
                elif _spec_is_num(ts) and _spec_is_num(dur_s) and ts > dur_s + 1e-6:
                    problems.append(f"globals.audio.emotion_curve[{k}].t_s={ts}s "
                                    f"超出 globals.duration_s={dur_s}s")
                if lv is not None and (not _spec_is_num(lv) or lv < 0 or lv > 1):
                    problems.append(f"globals.audio.emotion_curve[{k}].level 必须是 0~1，实际 {lv!r}")
        sfx = audio.get("sfx")
        if sfx is not None and not isinstance(sfx, list):
            problems.append("globals.audio.sfx 必须是数组")
        voice = _obj(audio.get("voice"), "globals.audio.voice")
        if voice is not None:
            vol = voice.get("volume")
            if vol is not None and (not _spec_is_num(vol) or vol < 0 or vol > 1):
                problems.append(f"globals.audio.voice.volume 必须是 0~1，实际 {vol!r}")
        rr = audio.get("retime_requests")
        if rr is not None and not isinstance(rr, list):
            problems.append("globals.audio.retime_requests 必须是数组")
        elif isinstance(rr, list):
            for k, item in enumerate(rr):
                if not isinstance(item, dict):
                    problems.append(f"globals.audio.retime_requests[{k}] 必须是对象")
                    continue
                for key in ("from_s", "to_s"):
                    v = item.get(key)
                    if v is not None and (not _spec_is_num(v) or v < 0):
                        problems.append(f"globals.audio.retime_requests[{k}].{key} 必须是 >=0 的秒数")
                if (_spec_is_num(item.get("from_s")) and _spec_is_num(item.get("to_s"))
                        and item["to_s"] <= item["from_s"]):
                    problems.append(f"globals.audio.retime_requests[{k}] 的 to_s 必须大于 from_s")

    for i, s in shots:
        meta = s.get("meta")
        if meta is None:
            continue
        if not isinstance(meta, dict):
            problems.append(f"shots[{i}].meta 必须是对象，实际 {type(meta).__name__}")
            continue
        role = meta.get("retention_role")
        if role is not None and role not in _PLAN_RETENTION:
            problems.append(f"shots[{i}].meta.retention_role 只能是 "
                            f"{'/'.join(_PLAN_RETENTION)}，实际 {role!r}")
        fn = meta.get("motion_function")
        if fn is not None and fn not in _PLAN_MOTION_FN:
            problems.append(f"shots[{i}].meta.motion_function 只能是 "
                            f"{'/'.join(_PLAN_MOTION_FN)}，实际 {fn!r}")
        for key in ("narrative_function", "viewer_question", "emotion", "select_reason",
                    "transition_reason", "transition_sound", "motion_reason", "layer_reason"):
            if key in meta and not isinstance(meta[key], str):
                problems.append(f"shots[{i}].meta.{key} 必须是字符串，实际 {meta[key]!r}")

        # layers：第二阶段的**规划承载位**。这里只查已知字段的类型/范围；
        # 不要求必填、不判层数/审美，未知键忽略；执行器仍以 visual/text/audio 为准。
        layers = s.get("layers")
        if layers is None:
            continue
        if not isinstance(layers, list):
            problems.append(f"shots[{i}].layers 必须是数组，实际 {type(layers).__name__}")
            continue
        vis = s.get("visual") if isinstance(s.get("visual"), dict) else {}
        shot_dur = None
        if _spec_is_num(s.get("src_in")) and _spec_is_num(s.get("src_out")):
            spd = vis.get("speed")
            if spd is None or (_spec_is_num(spd) and spd > 0):
                shot_dur = (float(s["src_out"]) - float(s["src_in"])) / (float(spd) if spd else 1.0)
        for k, layer in enumerate(layers):
            path = f"shots[{i}].layers[{k}]"
            if not isinstance(layer, dict):
                problems.append(f"{path} 必须是对象，实际 {type(layer).__name__}")
                continue
            typ = layer.get("type")
            if typ is not None and typ not in ("pip", "split", "text", "callout"):
                problems.append(f"{path}.type 只能是 pip/split/text/callout，实际 {typ!r}")
            if "material" in layer and not isinstance(layer["material"], str):
                problems.append(f"{path}.material 必须是字符串，实际 {layer['material']!r}")
            for key in ("src_in", "src_out", "start_s", "end_s", "scale"):
                if key in layer and not _spec_is_num(layer[key]):
                    problems.append(f"{path}.{key} 必须是数字，实际 {layer[key]!r}")
            if (_spec_is_num(layer.get("src_in")) and _spec_is_num(layer.get("src_out"))
                    and layer["src_out"] <= layer["src_in"]):
                problems.append(f"{path} 的 src_out 必须大于 src_in")
            if (_spec_is_num(layer.get("start_s")) and _spec_is_num(layer.get("end_s"))
                    and layer["end_s"] <= layer["start_s"]):
                problems.append(f"{path} 的 end_s 必须大于 start_s")
            if (_spec_is_num(layer.get("start_s")) and layer["start_s"] < 0
                    or _spec_is_num(layer.get("end_s")) and layer["end_s"] < 0):
                problems.append(f"{path} 的 start_s/end_s 不能为负")
            if (_spec_is_num(layer.get("end_s")) and shot_dur is not None
                    and layer["end_s"] > shot_dur + 1e-6):
                problems.append(f"{path}.end_s={layer['end_s']}s 超出该镜时长 {shot_dur:.3f}s")
            if _spec_is_num(layer.get("scale")) and layer["scale"] <= 0:
                problems.append(f"{path}.scale 必须 > 0，实际 {layer['scale']!r}")
            pos = layer.get("position")
            if pos is not None and (not isinstance(pos, list) or len(pos) != 2
                                    or not all(_spec_is_num(x) for x in pos)):
                problems.append(f"{path}.position 必须是 [x,y] 两个数字，实际 {pos!r}")
            if "track" in layer and not isinstance(layer["track"], str):
                problems.append(f"{path}.track 必须是字符串，实际 {layer['track']!r}")
            if "reason" in layer and not isinstance(layer["reason"], str):
                problems.append(f"{path}.reason 必须是字符串，实际 {layer['reason']!r}")


def spec_layer_placements(spec, facts) -> "tuple[list[dict], list[str]]":
    """把 `shots[].layers` 的 pip/split 解析成**绝对时间轴放置**（纯函数，可单测）。

    返回 `(placements, notes)`：
      placements = `{shot_id, layer_index, type, material, path, src_in, src_out,
                     target_start, target_dur, scale, position, flip, keyframes, track}`
      notes = 降级/跳过原因（缺素材、同名、源区间越界、落轨缩短、text/callout 未执行…）
    ⛔ 不执行文字/标注层：text/callout 仍走 `text[]` / 文字轨；这里只驱动 pip/split。
    ⛔ 不判审美：位置/缩放按 spec 原样；没给才用默认（pip 0.3 / split 0.5，居中）。
    """
    shots, bad = _spec_shots(spec)
    if bad:
        return [], bad
    index = _spec_material_index(_spec_facts_materials(facts))
    out, notes = [], []
    t0 = 0.0
    for i, s in shots:
        sid = str(s.get("id") if s.get("id") is not None else i + 1)
        si = _spec_number(s.get("src_in"))
        so = _spec_number(s.get("src_out"))
        vis = s.get("visual") if isinstance(s.get("visual"), dict) else {}
        spd = _spec_number(vis.get("speed")) or 1.0
        if si is None or so is None or so <= si or spd <= 0:
            notes.append(f"{sid}: 主镜源区间无效 ⇒ 其 layers 跳过")
            continue
        shot_dur = (so - si) / spd
        layers = s.get("layers")
        if layers is None:
            t0 += shot_dur
            continue
        if not isinstance(layers, list):
            notes.append(f"{sid}: layers 不是数组 ⇒ 跳过")
            t0 += shot_dur
            continue
        for k, layer in enumerate(layers):
            if not isinstance(layer, dict):
                notes.append(f"{sid}.layers[{k}]: 不是对象 ⇒ 跳过")
                continue
            typ = str(layer.get("type") or "pip").strip().lower()
            if typ not in ("pip", "split"):
                notes.append(f"{sid}.layers[{k}]: type={typ} 暂不执行"
                             f"（只驱动 pip/split；文字/标注走 text[] 或文字轨）")
                continue
            name = str(layer.get("material") or "").strip()
            if not name:
                notes.append(f"{sid}.layers[{k}]: 缺 material ⇒ 跳过")
                continue
            bucket = index.get(name.lower()) or []
            if not bucket:
                notes.append(f"{sid}.layers[{k}]: 素材 \"{name}\" 不在事实里 ⇒ 跳过")
                continue
            if len(bucket) > 1:
                notes.append(f"{sid}.layers[{k}]: 素材 \"{name}\" 同名 {len(bucket)} 个"
                             f" ⇒ 无法唯一定位，跳过")
                continue
            mat = bucket[0]
            path = str(mat.get("path") or "").strip()
            if not path:
                notes.append(f"{sid}.layers[{k}]: 素材 \"{name}\" 没有 path ⇒ 跳过")
                continue
            start_rel = _spec_number(layer.get("start_s"))
            start_rel = 0.0 if start_rel is None else start_rel
            end_rel = _spec_number(layer.get("end_s"))
            end_rel = shot_dur if end_rel is None else end_rel
            if start_rel < 0 or end_rel <= start_rel:
                notes.append(f"{sid}.layers[{k}]: 镜内时间 {start_rel}–{end_rel}s 无效 ⇒ 跳过")
                continue
            if end_rel > shot_dur + 1e-6:
                notes.append(f"{sid}.layers[{k}]: end_s={end_rel:.3f}s 超出镜长"
                             f" {shot_dur:.3f}s ⇒ 截到镜尾")
                end_rel = shot_dur
            target_dur = end_rel - start_rel
            if target_dur <= 1e-6:
                notes.append(f"{sid}.layers[{k}]: 镜内可用时长 0 ⇒ 跳过")
                continue
            src_in = _spec_number(layer.get("src_in"))
            src_in = 0.0 if src_in is None else src_in
            if src_in < 0:
                notes.append(f"{sid}.layers[{k}]: src_in={src_in}s < 0 ⇒ 从 0 取")
                src_in = 0.0
            mat_dur = _spec_material_seconds(mat)
            if mat_dur is not None and src_in >= mat_dur - 1e-6:
                notes.append(f"{sid}.layers[{k}]: src_in={src_in:.3f}s 已到素材末尾"
                             f"（{mat_dur:.3f}s）⇒ 跳过")
                continue
            src_out = _spec_number(layer.get("src_out"))
            if src_out is None:
                src_out = src_in + target_dur
            if mat_dur is not None and src_out > mat_dur:
                notes.append(f"{sid}.layers[{k}]: src_out={src_out:.3f}s 超出素材"
                             f" {mat_dur:.3f}s ⇒ 截到片尾")
                src_out = mat_dur
            if src_out - src_in < target_dur - 1e-6:
                notes.append(f"{sid}.layers[{k}]: 源可用 {src_out - src_in:.3f}s"
                             f" < 落轨 {target_dur:.3f}s ⇒ 按源长缩短")
                target_dur = src_out - src_in
            if target_dur <= 1e-6:
                notes.append(f"{sid}.layers[{k}]: 源区间不足 ⇒ 跳过")
                continue
            scale = _spec_number(layer.get("scale"))
            if scale is None or scale <= 0:
                scale = 0.3 if typ == "pip" else 0.5
            pos = layer.get("position")
            if not (isinstance(pos, list) and len(pos) == 2
                    and all(_spec_number(x) is not None for x in pos)):
                pos = [0.0, 0.0]
            track = str(layer.get("track") or "画中画").strip() or "画中画"
            out.append({
                "shot_id": sid,
                "layer_index": k,
                "type": typ,
                "material": name,
                "path": path,
                "src_in": round(float(src_in), 3),
                "src_out": round(float(src_out), 3),
                "target_start": round(t0 + start_rel, 3),
                "target_dur": round(float(target_dur), 3),
                "scale": float(scale),
                "position": [float(pos[0]), float(pos[1])],
                "flip": layer.get("flip") if isinstance(layer.get("flip"), dict) else {},
                "keyframes": layer.get("keyframes") if isinstance(layer.get("keyframes"), list) else [],
                "track": track,
            })
        t0 += shot_dur
    return out, notes


def _spec_check_layer_materials(shots, index, problems, rescan_hint="") -> None:
    """layers 的 pip/split 必须能唯一定位素材；text/callout 不要求。"""
    for i, s in shots:
        layers = s.get("layers")
        if not isinstance(layers, list):
            continue
        for k, layer in enumerate(layers):
            if not isinstance(layer, dict):
                continue
            typ = str(layer.get("type") or "pip").strip().lower()
            if typ not in ("pip", "split"):
                continue
            name = str(layer.get("material") or "").strip()
            path = f"shots[{i}].layers[{k}]"
            if not name:
                problems.append(f"{path}.material 为空（{typ} 层要写事实里的素材名）")
                continue
            bucket = index.get(name.lower()) or []
            if not bucket:
                have = "、".join(sorted(index.keys())[:8]) or "空"
                problems.append(f"{path}.material=\"{name}\" 不在本事实里（有：{have}）"
                                f"{rescan_hint}")
                continue
            if len(bucket) > 1:
                problems.append(f"{path}.material=\"{name}\" 在事实里有 {len(bucket)} 个"
                                f"同名文件 -> 无法唯一定位，先改名或换一个")
                continue
            mat = bucket[0]
            md = _spec_material_seconds(mat)
            si = _spec_number(layer.get("src_in"))
            so = _spec_number(layer.get("src_out"))
            if si is not None and si < 0:
                problems.append(f"{path}.src_in={si} 不能为负")
            if md is not None and si is not None and si >= md - 1e-6:
                problems.append(f"{path}.src_in={si}s 已到素材末尾（{md:.3f}s）")
            if md is not None and so is not None and so > md + 1e-6:
                problems.append(f"{path}.src_out={so}s 超出素材时长 {md:.3f}s")


def spec_sample_capacity_note(spec, facts) -> str:
    """样片是快切档、成片段数远高于素材段数 ⇒ 给一条**建议型**提示（⛔ 不改 rc）。

    为什么只提示：同款是风格参考，不是段数配方；快样片用 4 段素材排 19 镜，
    很可能是把同一段素材硬拆。这里只把“计划段数 / 不同素材数”摆出来，让模型
    自己判断内容是否需要；⛔ 不做硬上限、不拦出片。
    """
    if not isinstance(spec, dict) or not isinstance(facts, dict):
        return ""
    sample = facts.get("sample")
    if not isinstance(sample, dict):
        return ""
    rh = sample.get("rhythm") if isinstance(sample.get("rhythm"), dict) else {}
    try:
        avg = float(rh.get("avg_shot_s") or 0)
    except (TypeError, ValueError):
        return ""
    if not avg or avg > 1.0:
        return ""
    shots, _bad = _spec_shots(spec)
    mats = {str(s.get("material") or "").strip().lower() for _i, s in shots}
    mats.discard("")
    if not shots or not mats:
        return ""
    limit = max(4, len(mats) * 2)
    if len(shots) <= limit:
        return ""
    return (f"sample-capacity=样片段均 {avg:.2f}s（快切），成片计划 {len(shots)} 段"
            f" / {len(mats)} 个不同素材（平均每个素材切 {len(shots) / len(mats):.1f} 次）"
            f" ⇒ 按“每个素材最多 2 次”的承载，{len(mats)} 个素材约 {limit} 段；"
            f"同一场景第 3 次回来最容易显得重复——没有明确内容理由就合并相邻同素材镜到 ≤{limit} 段"
            f"（⛔ 不是硬性上限、不拦 rc；段数只说明样片偏快）")


REVISION_OPS = ("keep", "cut", "retime", "restyle", "reorder", "retext", "relayer")


def apply_revision_ops(spec, doc):
    """Stage 3 最小结构化修订：keep / cut / retime / restyle / reorder / retext / relayer。

    返回 `(revised_spec, notes)`；坏 op 抛 `ValueError`（CLI 打 FAIL，不静默改）。
    ⛔ 不做全片重生成：只动点名的镜头；cut/retime 后按剩余镜头重算 `globals.duration_s`。
    `restyle` 只改 `visual.filter/effect/transition_out/anim`，时间轴/文字/音频不碰；
    target 写 `all` 表示整片换/删同一项（例如全片删光晕、全片换高清）。
    `reorder` 把 target 移到 `to`（1 起，按执行到该 op 时的镜头顺序），不改源区间与时长；
    多条按顺序执行，后一条的 `to` 以前一条的结果为准。
    `retext` 改 `shots[].text[]` 里已有的第 N 条（1 起）：`content`/`start_s`/`end_s`/`role`/`anim`；
    时间仍按成片时间轴，不改画面/音频，也不增删文字条数。
    `relayer` 改 `shots[].layers[]` 里已有的 pip/split 第 N 层（1 起）：素材/镜内时间/源区间/
    scale/position/track/type；镜内时间相对镜头起点，不改主轨画面/文字/音频，也不增删图层。
    """
    if not isinstance(spec, dict):
        raise ValueError("spec 必须是对象")
    if not isinstance(doc, dict) or not isinstance(doc.get("ops"), list):
        raise ValueError('ops 文件需要 {"ops": [...]}')
    out = copy.deepcopy(spec)
    shots = out.get("shots")
    if not isinstance(shots, list) or not shots:
        raise ValueError("spec.shots 必须是非空数组")
    by_id = {}
    for s in shots:
        if isinstance(s, dict) and s.get("id") is not None:
            by_id[str(s.get("id"))] = s
    notes, changed = [], False
    for idx, op in enumerate(doc.get("ops") or []):
        if not isinstance(op, dict):
            raise ValueError(f"ops[{idx}] 必须是对象")
        name = str(op.get("op") or "").strip().lower()
        target = str(op.get("target") or "").strip()
        if name not in REVISION_OPS:
            raise ValueError(f"ops[{idx}].op 只能是 {'/'.join(REVISION_OPS)}，实际 {name!r}")
        if not target:
            raise ValueError(f"ops[{idx}] 缺 target（镜头 id；restyle 可写 all）")
        why = str(op.get("why") or "").strip()
        if name == "keep":
            if target not in by_id:
                raise ValueError(f"ops[{idx}] target={target} 不在 shots 里")
            notes.append(f"keep {target}" + (f"（{why}）" if why else ""))
            continue
        if name == "restyle":
            vals = {}
            for key in ("filter", "effect", "transition_out", "animation"):
                if key not in op:
                    continue
                val = op.get(key)
                if val is not None and (not isinstance(val, str) or not val.strip()):
                    raise ValueError(f"ops[{idx}].{key} 必须是字符串或 null")
                vals[key] = val.strip() if isinstance(val, str) else None
            if "anim" in op:
                anim = op.get("anim")
                if anim is not None:
                    if not isinstance(anim, dict):
                        raise ValueError(f"ops[{idx}].anim 必须是对象或 null")
                    unknown = [k for k in anim if k not in ("intro", "outro", "group")]
                    if unknown:
                        raise ValueError(f"ops[{idx}].anim 不认识的槽 {unknown}（只认 intro/outro/group）")
                    clean = {}
                    for slot in ("intro", "outro", "group"):
                        if slot not in anim:
                            continue
                        sv = anim.get(slot)
                        if sv is not None and (not isinstance(sv, str) or not sv.strip()):
                            raise ValueError(f"ops[{idx}].anim.{slot} 必须是字符串或 null")
                        clean[slot] = sv.strip() if isinstance(sv, str) else None
                    if not clean:
                        raise ValueError(f"ops[{idx}].anim 至少给 intro/outro/group 一个")
                    anim = clean
                vals["anim"] = anim
            if not vals:
                raise ValueError(f"ops[{idx}].restyle 至少给 filter/effect/transition_out/anim 一个")
            if "anim" in vals and "animation" in vals:
                raise ValueError(f"ops[{idx}] 的 anim 与 animation 只能写一个（推荐 anim）")
            if target.lower() == "all":
                targets = [s for s in shots if isinstance(s, dict)]
            elif target in by_id:
                targets = [by_id[target]]
            else:
                raise ValueError(f"ops[{idx}] target={target} 不在 shots 里（restyle 也可写 all）")
            for seg in targets:
                vis = seg.get("visual")
                if not isinstance(vis, dict):
                    vis = {}
                    seg["visual"] = vis
                for key, val in vals.items():
                    vis[key] = val
                # spec 口径：新 transition{type,duration_s} 与旧 transition_out 二选一
                if "transition_out" in vals:
                    vis.pop("transition", None)
                # spec 口径：anim 与旧 animation 二选一，改一边就把另一边清掉
                if "anim" in vals and "animation" not in vals:
                    vis.pop("animation", None)
                if "animation" in vals and "anim" not in vals:
                    vis.pop("anim", None)
            parts = []
            for key, label in (("filter", "滤镜"), ("effect", "特效"),
                               ("transition_out", "转场")):
                if key in vals:
                    parts.append(f"{label}={vals[key] or '无'}")
            if "anim" in vals:
                a = vals["anim"]
                parts.append("动画=" + ("无" if a is None else "/".join(
                    f"{k}:{v or '无'}" for k, v in a.items())))
            if "animation" in vals:
                parts.append(f"动画={vals['animation'] or '无'}")
            notes.append(f"restyle {target}（{'；'.join(parts)}）"
                         + (f"（{why}）" if why else ""))
            continue
        if target not in by_id:
            raise ValueError(f"ops[{idx}] target={target} 不在 shots 里")
        if name == "reorder":
            if "to" not in op:
                raise ValueError(f"ops[{idx}] reorder 缺 to（1 起的镜头位置）")
            to = op.get("to")
            if not isinstance(to, int) or isinstance(to, bool):
                raise ValueError(f"ops[{idx}].to 必须是整数")
            if to < 1 or to > len(shots):
                raise ValueError(f"ops[{idx}].to={to} 超出范围 1–{len(shots)}")
            seg = by_id[target]
            old = shots.index(seg) + 1
            shots.remove(seg)
            shots.insert(to - 1, seg)
            notes.append(f"reorder {target} {old}->{to}" + (f"（{why}）" if why else ""))
            continue
        if name == "retext":
            if "text_index" not in op:
                raise ValueError(f"ops[{idx}] retext 缺 text_index（第几条文字，1 起）")
            tidx = op.get("text_index")
            if not isinstance(tidx, int) or isinstance(tidx, bool):
                raise ValueError(f"ops[{idx}].text_index 必须是整数")
            seg = by_id[target]
            texts = seg.get("text")
            if not isinstance(texts, list) or not texts:
                raise ValueError(f"ops[{idx}] target={target} 没有 text[] 可改")
            if tidx < 1 or tidx > len(texts):
                raise ValueError(f"ops[{idx}].text_index={tidx} 超出范围 1–{len(texts)}")
            item = texts[tidx - 1]
            if not isinstance(item, dict):
                raise ValueError(f"ops[{idx}] target={target} text[{tidx}] 不是对象")
            vals = {}
            if "content" in op:
                val = op.get("content")
                if not isinstance(val, str) or not val.strip():
                    raise ValueError(f"ops[{idx}].content 必须是非空字符串")
                vals["content"] = val.strip()
            if "role" in op:
                val = op.get("role")
                if not isinstance(val, str) or not val.strip():
                    raise ValueError(f"ops[{idx}].role 必须是非空字符串")
                vals["role"] = val.strip()
            for key in ("start_s", "end_s"):
                if key not in op:
                    continue
                val = op.get(key)
                if not isinstance(val, (int, float)) or isinstance(val, bool):
                    raise ValueError(f"ops[{idx}].{key} 必须是数字")
                if float(val) < 0:
                    raise ValueError(f"ops[{idx}].{key} 不能为负")
                vals[key] = round(float(val), 3)
            if "anim" in op:
                anim = op.get("anim")
                if anim is not None:
                    if not isinstance(anim, dict):
                        raise ValueError(f"ops[{idx}].anim 必须是对象或 null")
                    unknown = [k for k in anim if k not in ("intro", "outro", "loop")]
                    if unknown:
                        raise ValueError(f"ops[{idx}].anim 不认识的槽 {unknown}（只认 intro/outro/loop）")
                    clean = {}
                    for slot in ("intro", "outro", "loop"):
                        if slot not in anim:
                            continue
                        sv = anim.get(slot)
                        if sv is not None and (not isinstance(sv, str) or not sv.strip()):
                            raise ValueError(f"ops[{idx}].anim.{slot} 必须是字符串或 null")
                        clean[slot] = sv.strip() if isinstance(sv, str) else None
                    if not clean:
                        raise ValueError(f"ops[{idx}].anim 至少给 intro/outro/loop 一个")
                    anim = clean
                vals["anim"] = anim
            if not vals:
                raise ValueError(f"ops[{idx}].retext 至少给 content/start_s/end_s/role/anim 一个")
            if "start_s" in vals or "end_s" in vals:
                cur_s = _spec_number(item.get("start_s"))
                cur_e = _spec_number(item.get("end_s"))
                ns = vals.get("start_s", cur_s)
                ne = vals.get("end_s", cur_e)
                if ns is None or ne is None:
                    raise ValueError(f"ops[{idx}] 原文字 start_s/end_s 缺失，先同时给 start_s 和 end_s")
                if not (0 <= ns < ne):
                    raise ValueError(f"ops[{idx}] 文字时间无效：start_s={ns:g} end_s={ne:g}"
                                     f"（必须 0 <= start < end）")
                g = out.get("globals")
                gdur = _spec_number(g.get("duration_s")) if isinstance(g, dict) else None
                if gdur is not None and ne > gdur + 0.01:
                    raise ValueError(f"ops[{idx}].end_s={ne:g}s 超过成片时长 {gdur:g}s")
            item.update(vals)
            parts = []
            if "content" in vals:
                parts.append(f"文案={vals['content']}")
            if "start_s" in vals or "end_s" in vals:
                parts.append(f"时间={vals.get('start_s', item.get('start_s'))}-"
                             f"{vals.get('end_s', item.get('end_s'))}s")
            if "role" in vals:
                parts.append(f"角色={vals['role']}")
            if "anim" in vals:
                a = vals["anim"]
                parts.append("动画=" + ("无" if a is None else "/".join(
                    f"{k}:{v or '无'}" for k, v in a.items())))
            notes.append(f"retext {target} text[{tidx}]（{'；'.join(parts)}）"
                         + (f"（{why}）" if why else ""))
            continue
        if name == "relayer":
            if "layer_index" not in op:
                raise ValueError(f"ops[{idx}] relayer 缺 layer_index（第几层，1 起）")
            lidx = op.get("layer_index")
            if not isinstance(lidx, int) or isinstance(lidx, bool):
                raise ValueError(f"ops[{idx}].layer_index 必须是整数")
            seg = by_id[target]
            layers = seg.get("layers")
            if not isinstance(layers, list) or not layers:
                raise ValueError(f"ops[{idx}] target={target} 没有 layers[] 可改")
            if lidx < 1 or lidx > len(layers):
                raise ValueError(f"ops[{idx}].layer_index={lidx} 超出范围 1–{len(layers)}")
            layer = layers[lidx - 1]
            if not isinstance(layer, dict):
                raise ValueError(f"ops[{idx}] target={target} layers[{lidx}] 不是对象")
            cur_type = str(layer.get("type") or "pip").strip().lower()
            if cur_type not in ("pip", "split"):
                raise ValueError(f"ops[{idx}] target={target} layers[{lidx}] 是 {cur_type}，"
                                 f"relayer 只改 pip/split 层（文字走 retext）")
            vals = {}
            if "type" in op:
                typ = op.get("type")
                if typ not in ("pip", "split"):
                    raise ValueError(f"ops[{idx}].type 只能是 pip/split")
                vals["type"] = typ
            if "material" in op:
                val = op.get("material")
                if not isinstance(val, str) or not val.strip():
                    raise ValueError(f"ops[{idx}].material 必须是非空字符串")
                vals["material"] = val.strip()
            for key in ("src_in", "src_out", "start_s", "end_s"):
                if key not in op:
                    continue
                val = op.get(key)
                if not isinstance(val, (int, float)) or isinstance(val, bool):
                    raise ValueError(f"ops[{idx}].{key} 必须是数字")
                if float(val) < 0:
                    raise ValueError(f"ops[{idx}].{key} 不能为负")
                vals[key] = round(float(val), 3)
            if ("src_in" in vals) != ("src_out" in vals):
                raise ValueError(f"ops[{idx}] 源区间要成对给 src_in/src_out")
            if "src_in" in vals and vals["src_out"] <= vals["src_in"]:
                raise ValueError(f"ops[{idx}] 的 src_out 必须大于 src_in")
            if ("start_s" in vals) != ("end_s" in vals):
                raise ValueError(f"ops[{idx}] 镜内时间要成对给 start_s/end_s")
            if "start_s" in vals:
                if not (0 <= vals["start_s"] < vals["end_s"]):
                    raise ValueError(f"ops[{idx}] 镜内时间无效：start_s={vals['start_s']:g} "
                                     f"end_s={vals['end_s']:g}（必须 0 <= start < end）")
                si = _spec_number(seg.get("src_in"))
                so = _spec_number(seg.get("src_out"))
                sp = _spec_number((seg.get("visual") or {}).get("speed")) or 1.0
                if si is not None and so is not None and so > si and sp > 0:
                    shot_dur = (so - si) / sp
                    if vals["end_s"] > shot_dur + 1e-6:
                        raise ValueError(f"ops[{idx}].end_s={vals['end_s']:g}s "
                                         f"超出该镜时长 {shot_dur:.3f}s")
            if "scale" in op:
                val = op.get("scale")
                if not isinstance(val, (int, float)) or isinstance(val, bool) or float(val) <= 0:
                    raise ValueError(f"ops[{idx}].scale 必须是 >0 的数字")
                vals["scale"] = round(float(val), 3)
            if "position" in op:
                pos = op.get("position")
                if (not isinstance(pos, list) or len(pos) != 2
                        or not all(isinstance(x, (int, float)) and not isinstance(x, bool)
                                   for x in pos)):
                    raise ValueError(f"ops[{idx}].position 必须是 [x,y] 两个数字")
                vals["position"] = [round(float(pos[0]), 3), round(float(pos[1]), 3)]
            if "track" in op:
                val = op.get("track")
                if not isinstance(val, str) or not val.strip():
                    raise ValueError(f"ops[{idx}].track 必须是非空字符串")
                vals["track"] = val.strip()
            if "reason" in op:
                val = op.get("reason")
                if not isinstance(val, str) or not val.strip():
                    raise ValueError(f"ops[{idx}].reason 必须是非空字符串")
                vals["reason"] = val.strip()
            if not vals:
                raise ValueError(f"ops[{idx}].relayer 至少给 type/material/时间/源区间/scale/"
                                 f"position/track/reason 一个")
            layer.update(vals)
            parts = []
            if "material" in vals:
                parts.append(f"素材={vals['material']}")
            if "type" in vals:
                parts.append(f"类型={vals['type']}")
            if "start_s" in vals:
                parts.append(f"镜内={vals['start_s']}-{vals['end_s']}s")
            if "src_in" in vals:
                parts.append(f"源={vals['src_in']}-{vals['src_out']}s")
            if "scale" in vals:
                parts.append(f"缩放={vals['scale']:g}")
            if "position" in vals:
                parts.append(f"位置={vals['position']}")
            if "track" in vals:
                parts.append(f"轨道={vals['track']}")
            if "reason" in vals:
                parts.append(f"图层说明={vals['reason']}")
            notes.append(f"relayer {target} layers[{lidx}]（{'；'.join(parts)}）"
                         + (f"（{why}）" if why else ""))
            continue
        if name == "cut":
            shots.remove(by_id[target])
            by_id.pop(target, None)
            changed = True
            notes.append(f"cut {target}" + (f"（{why}）" if why else ""))
            continue
        seg = by_id[target]
        nums = {}
        for key in ("src_in", "src_out"):
            val = op.get(key)
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                raise ValueError(f"ops[{idx}].{key} 必须是数字")
            if float(val) < 0:
                raise ValueError(f"ops[{idx}].{key} 不能为负")
            nums[key] = round(float(val), 3)
        if nums["src_out"] <= nums["src_in"]:
            raise ValueError(f"ops[{idx}] 的 src_out 必须大于 src_in")
        seg["src_in"], seg["src_out"] = nums["src_in"], nums["src_out"]
        changed = True
        notes.append(f"retime {target} -> {nums['src_in']}–{nums['src_out']}s"
                     + (f"（{why}）" if why else ""))
    if not shots:
        raise ValueError("cut 不能把所有镜头都删光")
    if changed:
        total, ok = 0.0, True
        for s in shots:
            try:
                si, so = float(s.get("src_in")), float(s.get("src_out"))
                sp = float(((s.get("visual") or {}).get("speed") or 1.0))
            except (TypeError, ValueError):
                ok = False
                break
            if so <= si or sp <= 0:
                ok = False
                break
            total += (so - si) / sp
        if ok and total > 0:
            g = out.setdefault("globals", {})
            if isinstance(g, dict):
                g["duration_s"] = round(total, 3)
                notes.append(f"duration_s -> {round(total, 3)}s（按剩余镜头重算）")
    out.pop("revision_ops", None)
    return out, notes


def spec_preflight(spec, facts, request="") -> "list[str]":
    """S2 预检（详细设计 §6.2）。返回空列表=通过；非空=逐条“哪不对 + 怎么改”。

    ⚠️ 只判技术错误与用户明确要求；审美/方案自洽不在这里判（S5 只报数）。
    ⚠️ evidence 里的 sample.* 在 preflight 阶段因“本轮可能没有画像”而跳过；
        P2 接线时用真实 sample 调 spec_evidence_check 复核。
    """
    problems: "list[str]" = []
    if not isinstance(spec, dict):
        return ["spec 顶层必须是对象"]

    # ① version
    ver = _spec_number(spec.get("version"))
    if int(ver or 0) != SPEC_VERSION:
        problems.append(f"spec version 必须是 {SPEC_VERSION}，实际是 {spec.get('version')!r}")

    # ② shots 非空 / 元素是对象 / id 唯一
    shots, bad = _spec_shots(spec)
    problems.extend(bad)
    ids = set()
    for i, s in shots:
        sid = s.get("id")
        if sid is None or str(sid).strip() == "":
            problems.append(f"shots[{i}] 缺 id（每个镜头要一个稳定编号）")
        elif str(sid) in ids:
            problems.append(f"shots[{i}] id={sid} 与前面的镜头重复")
        else:
            ids.add(str(sid))

    # ③ 素材唯一解析
    mats = _spec_facts_materials(facts)
    index = _spec_material_index(mats)
    _md = str((facts or {}).get("materials_dir") or "").strip() if isinstance(facts, dict) else ""
    _rescan_hint = (f"；先跑 aj_rescan.py --in {_md} 补事实再重写 spec（--materials 只看不改）" if _md
                    else "；先跑 aj_rescan.py --in <素材夹> 补事实再重写 spec（--materials 只看不改）")
    used = []
    for i, s in shots:
        name = str(s.get("material") or "").strip()
        if not name:
            problems.append(f"shots[{i}] material 为空（写事实里的素材名）")
            continue
        bucket = index.get(name.lower()) or []
        if not bucket:
            have = "、".join(sorted(index.keys())[:8]) or "空"
            problems.append(f"shots[{i}] 素材 \"{name}\" 不在本事实里（有：{have}）"
                            f"{_rescan_hint}；read_image 能看 ≠ 事实能用")
            continue
        if len(bucket) > 1:
            problems.append(f"shots[{i}] 素材名 \"{name}\" 在事实里有 {len(bucket)} 个同名文件"
                            f" -> 无法唯一定位，先在素材夹改名或换一个")
            continue
        used.append((i, s, bucket[0]))

    # ③b layers 的素材也必须能唯一定位（pip/split；text/callout 不要求）
    _spec_check_layer_materials(shots, index, problems, _rescan_hint)

    # ⑤ canvas
    g = spec.get("globals") if isinstance(spec.get("globals"), dict) else {}
    if not isinstance(spec.get("globals"), dict):
        problems.append("globals 缺失或不是对象")
    cw, ch = _spec_canvas(g, problems)

    # ④ 窗口 / ⑤ 朝向冲突
    for i, s, m in used:
        _spec_check_window(i, s, m, problems)
        _spec_check_orientation(i, s, m, cw, ch, problems)

    # ⑥ 成片时长 / 用户点名时长
    dur_s = _spec_number(g.get("duration_s"))
    if dur_s is None or dur_s <= 0:
        problems.append(f"globals.duration_s 必须 > 0，实际 {g.get('duration_s')!r}")
    want_s = parse_target_seconds(request) if request else None
    if want_s and dur_s:
        diff = abs(dur_s - want_s)
        if diff > OUTPUT_DURATION_TOL_US / 1e6:
            problems.append(f"globals.duration_s={dur_s:.2f}s 与用户点名的 {want_s:.2f}s 差 {diff:.2f}s"
                            f"（容差 {OUTPUT_DURATION_TOL_US / 1e6:.1f}s）-> 按用户时长改"
                            f"（点名时长是硬要求；conflicts 不能替代；确需偏离先停下问用户）")

    # ⑦ BGM
    _spec_check_bgm(g, facts, index, problems)

    # ⑧ 文字
    for i, s in shots:
        _spec_check_text(i, s, dur_s, problems)

    # ⑨ 违禁（2026-11-08 起：特效/转场**不再有全片数量配额**，用户裁决「别设成片上限」；
    #    只保留违禁手法黑名单 —— 数量由内容需要决定，仍靠提示面「⛔ 不靠堆特效撑场」引导）
    _spec_check_forbidden(shots, problems)
    # ⑨b 新承载位的技术校验（anim/mask/fade/speed/text.anim）
    _spec_check_visual_extras(shots, problems)
    # ⑨c 导演式扩展字段（可选）：只做类型/范围；旧 spec 没有 ⇒ 安静
    _spec_check_planning_meta(g, shots, dur_s, problems)

    # ⑬ evidence（m[i].* 全解析；sample.* 在无画像时跳过）
    problems.extend(spec_evidence_check(spec, facts))

    return problems


# ── S2 用户明确要求 ──────────────────────────────────────────────────────────

def _spec_banned_techniques(request) -> "list[str]":
    """用户原话里被**明确否定**的违禁手法名（复用既有分句级否定判据）。"""
    low = str(request or "").lower()
    out = []
    for word in _FORBIDDEN_NAMES:
        at = low.find(word)
        while at >= 0:
            if _genre_hit_negated(low, at, word):
                if word not in out:
                    out.append(word)
                break
            at = low.find(word, at + len(word))
    return out


def spec_request_miss(spec, request, materials=None, sample=None) -> "list[str]":
    """S2：用户明确要求（点名素材 / 只剪 / 点名时长 / 点名禁用手法）没进 spec -> 逐条报告。

    ⚠️ 「点名样片」不算点名素材（2026-11-10 真机）：`照着 样片.mp4 的手法` 是**参考**，
       不是要求把样片剪进成片。事实里的样片名（`sample.sample.name`）从 `named` 剔除 ——
       否则预检会逼模型把样片画面塞进成片（真机原话：第 8 刀用了样片自己的画面，
       「原因是校验把它当成你点名的素材，要求必须用上」）。
    ⚠️ 点名 BGM 不在本函数判：它属于 S0 资源分叉（本机没有就停下问），
       预检阶段做不了“本机到底有没有”的判断（需要 facts.local_bgm 的完整语义）。
    """
    problems: "list[str]" = []
    if not isinstance(spec, dict) or not str(request or "").strip():
        return problems
    mats = [m for m in (materials or []) if isinstance(m, dict)]
    shots = [s for s in (spec.get("shots") or []) if isinstance(s, dict)]
    used = [str(s.get("material") or "").strip() for s in shots if str(s.get("material") or "").strip()]
    used_low = {u.lower() for u in used}
    named = named_materials(request, mats) if mats else []
    _smp_name = ""
    if isinstance(sample, dict) and isinstance(sample.get("sample"), dict):
        _smp_name = str(sample["sample"].get("name") or "")
    if _smp_name:
        named = [n for n in named if n.lower() != _smp_name.lower()]
    named_low = {n.lower() for n in named}

    for n in named:
        if n.lower() not in used_low:
            problems.append(f"你点名了素材 \"{n}\"，但 spec 里没用到"
                            + ("（\"只剪\" = spec 只能用点名素材）" if named_materials_only(request) else ""))

    if named_materials_only(request) and named:
        extra = [u for u in used if u.lower() not in named_low]
        if extra:
            problems.append("用户说\"只剪\" " + "、".join(named) + "，但 spec 还用了："
                            + "、".join(extra) + " -> 去掉这些素材，或先说明为什么必须用")

    want_s = parse_target_seconds(request)
    g = spec.get("globals") if isinstance(spec.get("globals"), dict) else {}
    dur_s = _spec_number(g.get("duration_s"))
    if want_s and dur_s:
        diff = abs(dur_s - want_s)
        if diff > OUTPUT_DURATION_TOL_US / 1e6:
            problems.append(f"用户点名要 {want_s:.2f}s，spec 的 globals.duration_s={dur_s:.2f}s（差 {diff:.2f}s，"
                            f"容差 {OUTPUT_DURATION_TOL_US / 1e6:.1f}s）")

    banned = _spec_banned_techniques(request)
    if banned:
        for s in shots:
            vis = s.get("visual") if isinstance(s.get("visual"), dict) else {}
            for slot in ("filter", "effect", "animation", "transition_out"):
                v = str(vis.get(slot) or "").strip()
                for bad in banned:
                    if bad and bad in v:
                        problems.append(f"用户明确说不要\"{bad}\"，但镜头 id={s.get('id')} 的 visual.{slot}=\"{v}\" 用了它")
    return problems


# ── S5 spec ↔ 草稿（只报可计算项）────────────────────────────────────────────

def _draft_track_segments(content, track_type=None) -> list:
    segs = []
    for _name, track in _iter_tracks(content if isinstance(content, dict) else {}):
        if not isinstance(track, dict):
            continue
        if track_type and str(track.get("type") or "").lower() != track_type:
            continue
        segs.extend(s for s in (track.get("segments") or []) if isinstance(s, dict))
    return segs


def _draft_main_video_segments(content) -> list:
    """主视频轨 = 段落总时长最大的 video 轨（画中画只做叠加，不参与分镜数对照）。"""
    best, best_us = [], -1
    for _name, track in _iter_tracks(content if isinstance(content, dict) else {}):
        if not isinstance(track, dict) or str(track.get("type") or "").lower() != "video":
            continue
        segs = [s for s in (track.get("segments") or []) if isinstance(s, dict)]
        total = sum(int((s.get("target_timerange") or {}).get("duration") or 0) for s in segs)
        if total > best_us:
            best, best_us = segs, total
    return best


SLIVER_MIN_S = 0.1          # 少于 3 帧（30fps）的镜头 = 一闪而过，观众记不住也看不清


def json_sliver_segments(content, min_s=SLIVER_MIN_S, limit=6) -> "list[str]":
    """主视频轨的**碎屑段**（短于 `min_s`）：真机卡点片首跑出现过 0.027s 的格。

    ⭐ 2026-11-11：卡点按拍细分时，最后剩不足一拍会被切成"闪一帧"。旧输出只在 `film` 行里
    报 `最短=0.027s`，模型容易看漏 ⇒ 单独一条可执行的 warn（⛔ 建议型，不进判据/不影响 rc）。
    """
    segs = _draft_main_video_segments(content)
    if not segs:
        return []
    id2name = _draft_material_names(content)
    bad = []
    for seg in segs:
        tr = seg.get("target_timerange") or {}
        try:
            dur = int(tr.get("duration") or 0) / 1e6
            start = int(tr.get("start") or 0) / 1e6
        except (TypeError, ValueError):
            continue
        if 0 < dur < min_s:
            name = id2name.get(str(seg.get("material_id") or ""), "")
            bad.append(f"{dur:.3f}s@{start:.2f}s" + (f" {name}" if name else ""))
    if not bad:
        return []
    shown = "、".join(bad[:limit]) + (f" 等 {len(bad)} 段" if len(bad) > limit else "")
    return [f"sliver_segments={len(bad)} 段短于 {min_s:.2f}s：{shown}"
            " —— 这是一闪而过的碎屑（观众只看到闪一下）。修法：把这一格并进相邻镜头，"
            "或丢弃（卡点片最短镜头建议 ≥0.2s）；只是建议，不进 rc"]


def _draft_material_names(content) -> dict:
    """素材 id -> 文件名：videos/images 取 path 末段，audios 优先 name。"""
    out = {}
    mats = content.get("materials") if isinstance(content, dict) else None
    if not isinstance(mats, dict):
        return out
    for key in ("videos", "images", "audios"):
        for m in (mats.get(key) or []):
            if not isinstance(m, dict) or not m.get("id"):
                continue
            name = str(m.get("name") or "").strip()
            if not name:
                p = str(m.get("path") or "").replace("\\", "/")
                name = p.rsplit("/", 1)[-1] if p else ""
            if name:
                out[str(m["id"])] = name
    return out


def _draft_tech_sets(content) -> dict:
    """成片实际落下的 滤镜/特效/动画/转场 名字集合（路径与 motion_line 同源）。"""
    mats = content.get("materials") if isinstance(content, dict) else {}
    if not isinstance(mats, dict):
        mats = {}
    out = {"filter": [], "effect": [], "animation": [], "transition": []}

    def add(key, name):
        n = str(name or "").strip()
        if n and n not in out[key]:
            out[key].append(n)

    for m in (mats.get("filters") or []):
        if isinstance(m, dict):
            add("filter", m.get("name"))
    for m in (mats.get("effects") or []):
        if not isinstance(m, dict):
            continue
        kind = str(m.get("type") or "")
        if kind == "filter":
            add("filter", m.get("name"))
        elif kind == "video_effect":
            add("effect", m.get("name"))
    for m in (mats.get("video_effects") or []):
        if isinstance(m, dict):
            add("effect", m.get("name"))
    for m in (mats.get("material_animations") or []):
        if not isinstance(m, dict):
            continue
        for a in (m.get("animations") or []):
            if isinstance(a, dict):
                add("animation", a.get("name"))
    for m in (mats.get("transitions") or []):
        if isinstance(m, dict):
            add("transition", m.get("name"))
    return out


_ANIM_ROLE_LABEL = {
    "intro": "入场动画", "outro": "出场动画", "group": "组合动画", "loop": "循环动画",
    "text_intro": "文字入场", "text_outro": "文字出场", "text_loop": "文字循环",
}
_VIDEO_ANIM_TYPE = {"in": "intro", "out": "outro", "group": "group", "loop": "loop"}
_TEXT_ANIM_TYPE = {"in": "text_intro", "out": "text_outro", "loop": "text_loop"}


def _draft_anim_roles(content) -> dict:
    """草稿里的动画**按角色**归类（入场/出场/组合/循环 ＋ 文字三类）。

    2026-11-13：旧口径把 `material_animations` 里所有名字并成一个集合 ⇒ spec 写"渐显"、
    脚本多挂一个出场就报 drift（做了反而挨警告）。这里改为按 `animations[].type`
    （in/out/group/loop）与所在轨道（text 轨 ⇒ 文字动画）分开，S5 才能逐角色对照。
    ⛔ 旧草稿没有 `type`、或被夹具直接写进 materials 的（无 extra_material_refs 关联）
       ⇒ 按旧口径算入场，保证存量行为不变。
    """
    roles = {k: [] for k in _ANIM_ROLE_LABEL}
    mats = (content or {}).get("materials") if isinstance(content, dict) else {}
    if not isinstance(mats, dict):
        return roles
    by_id = {}
    for m in (mats.get("material_animations") or []):
        if isinstance(m, dict):
            by_id[str(m.get("id") or "")] = m

    def put(key, name):
        if key in roles and name and name not in roles[key]:
            roles[key].append(name)

    def classify(am, ttype):
        for a in (am.get("animations") or []):
            if not isinstance(a, dict):
                continue
            name = str(a.get("name") or "").strip()
            typ = str(a.get("type") or "").strip().lower()
            if ttype == "text":
                put(_TEXT_ANIM_TYPE.get(typ, "text_intro"), name)
            elif ttype == "video":
                put(_VIDEO_ANIM_TYPE.get(typ, "intro"), name)

    used = set()
    for _name, track in _iter_tracks(content if isinstance(content, dict) else {}):
        ttype = str((track or {}).get("type") or "").lower()
        if ttype not in ("video", "text"):
            continue
        for seg in (track.get("segments") or []):
            for ref in ((seg or {}).get("extra_material_refs") or []):
                am = by_id.get(str(ref))
                if am is None:
                    continue
                used.add(str(ref))
                classify(am, ttype)
    for mid, am in by_id.items():
        if mid in used:
            continue
        for a in (am.get("animations") or []):
            if not isinstance(a, dict):
                continue
            name = str(a.get("name") or "").strip()
            typ = str(a.get("type") or "").strip().lower()
            put(_VIDEO_ANIM_TYPE.get(typ, "intro") if typ in _VIDEO_ANIM_TYPE else "intro", name)
    return roles


def _spec_anim_roles(spec) -> dict:
    """spec 里声明的动画角色（`visual.anim{intro,outro,group}` ＋ `text[].anim{intro,outro,loop}`）。

    ⛔ 旧字段 `visual.animation` 仍认，按**入场**算（与旧口径等价）。
    """
    roles = {k: [] for k in _ANIM_ROLE_LABEL}

    def put(key, name):
        name = str(name or "").strip()
        if name and name not in roles[key]:
            roles[key].append(name)

    for s in ((spec or {}).get("shots") or []):
        if not isinstance(s, dict):
            continue
        vis = s.get("visual") if isinstance(s.get("visual"), dict) else {}
        anim = vis.get("anim")
        if isinstance(anim, dict):
            for k in ("intro", "outro", "group"):
                put(k, anim.get(k))
        else:
            put("intro", vis.get("animation"))
        for t in (s.get("text") or []):
            ta = t.get("anim") if isinstance(t, dict) else None
            if isinstance(ta, dict):
                put("text_intro", ta.get("intro"))
                put("text_outro", ta.get("outro"))
                put("text_loop", ta.get("loop"))
    return roles


def _spec_masks(spec) -> list:
    out = []
    for s in ((spec or {}).get("shots") or []):
        vis = s.get("visual") if isinstance(s, dict) and isinstance(s.get("visual"), dict) else {}
        m = vis.get("mask")
        t = str(m.get("type") or "").strip() if isinstance(m, dict) else ""
        if t and t not in out:
            out.append(t)
    return out


def _draft_masks(content) -> list:
    mats = (content or {}).get("materials") if isinstance(content, dict) else {}
    out = []
    for m in ((mats or {}).get("masks") or []):
        name = str((m or {}).get("name") or "").strip() if isinstance(m, dict) else ""
        if name and name not in out:
            out.append(name)
    return out


def _spec_speeds(spec) -> list:
    out = []
    for s in ((spec or {}).get("shots") or []):
        vis = s.get("visual") if isinstance(s, dict) and isinstance(s.get("visual"), dict) else {}
        try:
            v = float(vis.get("speed"))
        except (TypeError, ValueError):
            continue
        if v > 0 and abs(v - 1.0) > 1e-6:
            v = round(v, 2)
            if v not in out:
                out.append(v)
    return out


def _draft_speeds(content) -> list:
    out = []
    for seg in _draft_main_video_segments(content):
        try:
            v = float(seg.get("speed"))
        except (TypeError, ValueError):
            continue
        if v > 0 and abs(v - 1.0) > 1e-6:
            v = round(v, 2)
            if v not in out:
                out.append(v)
    return out


def _spec_fades(spec) -> list:
    out = []
    for s in ((spec or {}).get("shots") or []):
        vis = s.get("visual") if isinstance(s, dict) and isinstance(s.get("visual"), dict) else {}
        f = vis.get("fade")
        if not isinstance(f, dict):
            continue
        try:
            a = round(float(f.get("in_s") or 0), 2)
            b = round(float(f.get("out_s") or 0), 2)
        except (TypeError, ValueError):
            continue
        if (a > 0 or b > 0) and (a, b) not in out:
            out.append((a, b))
    return out


def _draft_fades(content) -> list:
    """主视频轨片段挂的淡入淡出（库把视频 fade 也写进 `materials.audio_fades`）。"""
    mats = (content or {}).get("materials") if isinstance(content, dict) else {}
    by_id = {str(m.get("id") or ""): m for m in ((mats or {}).get("audio_fades") or [])
             if isinstance(m, dict)}
    out = []
    for seg in _draft_main_video_segments(content):
        for ref in ((seg or {}).get("extra_material_refs") or []):
            f = by_id.get(str(ref))
            if not f:
                continue
            a = round(float(f.get("fade_in_duration") or 0) / 1e6, 2)
            b = round(float(f.get("fade_out_duration") or 0) / 1e6, 2)
            if (a > 0 or b > 0) and (a, b) not in out:
                out.append((a, b))
    return out


def _map_segments_to_shots(segs, shots, id2name, tol=0.2):
    """把主视频轨段按**时间顺序**对到 spec 镜头下标；对不准就返回 None。

    ⭐ 2026-11-13（#3）：集合口径的 S5 分不清"蒙版挂错镜"（spec 写第 3 镜、脚本挂到第 1 镜
    ⇒ 名字集合照样相等 ⇒ 静默通过）。这里逐段对镜头：素材同名且源区间落在 `src_in..src_out`
    内即算命中，按拍点细分的多段会落在同一镜头 ⇒ 返回**段→镜头**的下标表。
    ⛔ 任何一段找不到归属 ⇒ None（调用方退回集合口径，别瞎猜）。
    """
    out = []
    pos = 0
    for seg in segs:
        name = str(id2name.get(str((seg or {}).get("material_id") or ""), "")).strip().lower()
        tr = (seg or {}).get("source_timerange") or {}
        try:
            a = float(tr.get("start") or 0) / 1e6
            du = float(tr.get("duration") or 0) / 1e6
        except (TypeError, ValueError):
            return None
        if not name or du <= 0:
            return None
        b = a + du
        hit = None
        for k in range(pos, len(shots)):
            sh = shots[k]
            if str(sh.get("material") or "").strip().lower() != name:
                continue
            lo, hi = _spec_number(sh.get("src_in")), _spec_number(sh.get("src_out"))
            if lo is None or hi is None:
                continue
            if a >= lo - tol and b <= hi + tol:
                hit = k
                break
        if hit is None:
            return None
        out.append(hit)
        pos = hit
    return out


def _mask_cfg_drift(spec_mask, draft_mask, dims) -> "list[str]":
    """蒙版参数偏差（`size/rotation/feather/rect_width/round_corner/中心`）。

    spec 的 `center_x/center_y` 是**素材像素**、`feather/round_corner` 是 0~100；
    草稿 `config` 里 center 归一化到 ±1、feather/roundCorner 归一化到 0~1（`add_mask` 实测）。
    ⛔ 素材宽高未知（夹具/旧草稿）⇒ 只比不需要宽高的那几项，不猜。
    """
    cfg = draft_mask.get("config") if isinstance(draft_mask.get("config"), dict) else {}

    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def want(key, default):
        v = num(spec_mask.get(key))
        return default if v is None else v

    parts = []
    size = want("size", 0.5)
    h = num(cfg.get("height"))
    if h is not None and abs(h - size) > 0.02:
        parts.append(f"size {size:g}/成片 {h:g}")
    rot = want("rotation", 0.0)
    r = num(cfg.get("rotation"))
    if r is not None and abs(r - rot) > 0.5:
        parts.append(f"rotation {rot:g}/成片 {r:g}")
    fe = want("feather", 0.0)
    f = num(cfg.get("feather"))
    if f is not None and abs(f - fe / 100) > 0.011:
        parts.append(f"feather {fe:g}/成片 {f * 100:g}")
    if str(spec_mask.get("type") or "").strip() == "矩形":
        rc = want("round_corner", 0.0)
        g = num(cfg.get("roundCorner"))
        if g is not None and abs(g - rc / 100) > 0.011:
            parts.append(f"round_corner {rc:g}/成片 {g * 100:g}")
        rw = want("rect_width", size)
        w = num(cfg.get("width"))
        if w is not None and abs(w - rw) > 0.02:
            parts.append(f"rect_width {rw:g}/成片 {w:g}")
    W, H = dims if dims else (0.0, 0.0)
    if W > 0 and H > 0:
        cx, cy = num(spec_mask.get("center_x")), num(spec_mask.get("center_y"))
        gx, gy = num(cfg.get("centerX")), num(cfg.get("centerY"))
        if cx is not None and gx is not None and abs(gx - cx / (W / 2)) > 0.02:
            parts.append(f"centerX {cx / (W / 2):.2f}/成片 {gx:.2f}")
        if cy is not None and gy is not None and abs(gy - cy / (H / 2)) > 0.02:
            parts.append(f"centerY {cy / (H / 2):.2f}/成片 {gy:.2f}")
    return parts


def _per_shot_visual_drift(content, segs, shots) -> "list[str] | None":
    """逐镜对照 蒙版/变速/淡入淡出；映射不了返回 None（调用方退回集合口径）。

    细分口径（按拍点把一个镜头切成多段是合法创作）：蒙版与变速要求**每一段**都挂；
    淡入只在首段、淡出只在尾段（中段挂着会闪）。
    """
    ordered = sorted(segs, key=lambda s: int(((s or {}).get("target_timerange") or {}).get("start") or 0))
    mapping = _map_segments_to_shots(ordered, shots, _draft_material_names(content))
    if mapping is None:
        return None
    mats = (content or {}).get("materials") if isinstance(content, dict) else {}
    mats = mats if isinstance(mats, dict) else {}
    mask_by_id = {str(m.get("id") or ""): m for m in (mats.get("masks") or []) if isinstance(m, dict)}
    fade_by_id = {str(m.get("id") or ""): m for m in (mats.get("audio_fades") or []) if isinstance(m, dict)}
    dims = {}
    for key in ("videos", "images"):
        for m in (mats.get(key) or []):
            if isinstance(m, dict) and m.get("id"):
                dims[str(m["id"])] = (float(m.get("width") or 0), float(m.get("height") or 0))

    def refs(seg):
        return [str(r) for r in ((seg or {}).get("extra_material_refs") or [])]

    def seg_masks(seg):
        return [mask_by_id[r] for r in refs(seg) if r in mask_by_id]

    def seg_fade(seg):
        for r in refs(seg):
            f = fade_by_id.get(r)
            if isinstance(f, dict):
                try:
                    return (float(f.get("fade_in_duration") or 0) / 1e6,
                            float(f.get("fade_out_duration") or 0) / 1e6)
                except (TypeError, ValueError):
                    return (0.0, 0.0)
        return (0.0, 0.0)

    def seg_speed(seg):
        try:
            return float((seg or {}).get("speed"))
        except (TypeError, ValueError):
            return 1.0                     # 草稿没写 speed = 原速（库只在变速时强调它）

    # 画中画/叠加轨上的蒙版也算“挂上了”（真机：第 2 张图做圆窗聚亮时，蒙版在叠加层，
    # 主轨本身不挂；S5 只看主轨会误报“没挂”）。按目标时间与 spec 镜头段重叠判定。
    main_ids = {id(s) for s in segs}
    other_masks = []
    for _name, tr in _iter_tracks(content if isinstance(content, dict) else {}):
        if not isinstance(tr, dict) or str(tr.get("type") or "").lower() != "video":
            continue
        for seg in (tr.get("segments") or []):
            if not isinstance(seg, dict) or id(seg) in main_ids:
                continue
            rng = seg.get("target_timerange") or {}
            try:
                a = int(rng.get("start") or 0) / 1e6
                b = a + int(rng.get("duration") or 0) / 1e6
            except (TypeError, ValueError):
                continue
            for m in seg_masks(seg):
                other_masks.append((str(m.get("name") or "").strip(), a, b))

    def covered_elsewhere(seg, want: str) -> bool:
        rng = (seg or {}).get("target_timerange") or {}
        try:
            a = int(rng.get("start") or 0) / 1e6
            b = a + int(rng.get("duration") or 0) / 1e6
        except (TypeError, ValueError):
            return False
        return any(name.lower() == want.lower() and s < b and e > a
                   for name, s, e in other_masks)

    issues = {"mask": [], "speed": [], "fade": []}
    for si, sh in enumerate(shots):
        pairs = [(i, ordered[i]) for i, k in enumerate(mapping) if k == si]
        if not pairs:
            continue
        k = si + 1
        vis = sh.get("visual") if isinstance(sh.get("visual"), dict) else {}

        # ── 蒙版：一个镜头一个（细分后每段都要挂同一个）──
        sm = vis.get("mask") if isinstance(vis.get("mask"), dict) else None
        want_type = str((sm or {}).get("type") or "").strip()
        if want_type:
            missing, wrong, params = [], [], []
            for pos, seg in pairs:
                got = seg_masks(seg)
                if not got:
                    if not covered_elsewhere(seg, want_type):
                        missing.append(pos + 1)
                    continue
                name = str(got[0].get("name") or "").strip()
                if name.lower() != want_type.lower():
                    wrong.append(f"主轨第 {pos + 1} 段是 {name or '?'}")
                    continue
                d = _mask_cfg_drift(sm, got[0], dims.get(str(seg.get("material_id") or "")))
                if d:
                    params.append(f"主轨第 {pos + 1} 段 " + "、".join(d))
            if missing:
                issues["mask"].append(
                    f"第 {k} 镜蒙版：spec 写 {want_type}，成片主轨第 "
                    f"{'、'.join(str(x) for x in missing)} 段没挂（本镜 {len(pairs)} 段，细分后每段都要挂）")
            if wrong:
                issues["mask"].append(f"第 {k} 镜蒙版：spec 写 {want_type}，成片{'；'.join(wrong)}")
            if params:
                issues["mask"].append(f"第 {k} 镜蒙版参数：{'；'.join(params)}")
        else:
            extra = []
            for _pos, seg in pairs:
                got = seg_masks(seg)
                if got:
                    extra.append(str(got[0].get("name") or "?"))
            if extra:
                issues["mask"].append(f"第 {k} 镜蒙版：spec 没写，成片挂了 {'、'.join(extra)}")

        # ── 变速：spec 写了几倍，这一镜的每一段就该是几倍 ──
        sp = None
        try:
            sp = float(vis.get("speed"))
        except (TypeError, ValueError):
            sp = None
        vals = [(pos, v) for pos, seg in pairs for v in [seg_speed(seg)] if v is not None]
        if sp and sp > 0:
            off = [f"主轨第 {pos + 1} 段 {v:g}×" for pos, v in vals if abs(v - sp) > 0.01]
            if off:
                issues["speed"].append(f"第 {k} 镜变速：spec 写 {sp:g}×，成片{'；'.join(off)}")
        else:
            off = [f"主轨第 {pos + 1} 段 {v:g}×" for pos, v in vals if abs(v - 1.0) > 0.01]
            if off:
                issues["speed"].append(f"第 {k} 镜变速：spec 没写（按 1×），成片{'；'.join(off)}")

        # ── 淡入淡出：首段带淡入、尾段带淡出，中段不该有 ──
        f = vis.get("fade") if isinstance(vis.get("fade"), dict) else None
        try:
            fin = float((f or {}).get("in_s") or 0)
            fout = float((f or {}).get("out_s") or 0)
        except (TypeError, ValueError):
            fin = fout = 0.0
        first_seg, last_seg = pairs[0][1], pairs[-1][1]
        gin, gout = seg_fade(first_seg)
        lin, lout = seg_fade(last_seg)
        if fin > 0 or fout > 0:
            bad = []
            if abs(gin - fin) > 0.05:
                bad.append(f"首段 in={gin:g}s")
            if abs(lout - fout) > 0.05:
                bad.append(f"尾段 out={lout:g}s")
            if len(pairs) > 1:
                if gout > 0.02:
                    bad.append(f"首段 out={gout:g}s（细分后不该在首段淡出）")
                if lin > 0.02:
                    bad.append(f"尾段 in={lin:g}s（细分后不该在尾段淡入）")
            for pos, seg in pairs[1:-1]:
                a, b = seg_fade(seg)
                if a > 0.02 or b > 0.02:
                    bad.append(f"主轨第 {pos + 1} 段（中段）in={a:g}s/out={b:g}s")
            if bad:
                issues["fade"].append(
                    f"第 {k} 镜淡入淡出：spec 写 in={fin:g}s/out={fout:g}s，成片{'；'.join(bad)}")
        else:
            extra = []
            for pos, seg in pairs:
                a, b = seg_fade(seg)
                if a > 0.02 or b > 0.02:
                    extra.append(f"主轨第 {pos + 1} 段 in={a:g}s/out={b:g}s")
            if extra:
                issues["fade"].append(f"第 {k} 镜淡入淡出：spec 没写，成片{'；'.join(extra)}")

    out = []
    for items in issues.values():
        if len(items) > 4:
            items = items[:4] + [f"…另有 {len(items) - 4} 镜同类"]
        out.extend(items)
    return out


def _enum_name_ok(cls, name: str) -> bool:
    """枚举名叫得对不对：优先 `from_name`（忽略大小写/空格/下划线），退回归一化比对。"""
    name = str(name or "").strip()
    if not name:
        return True
    fn = getattr(cls, "from_name", None)
    if callable(fn):
        try:
            fn(name)
            return True
        except Exception:                                          # noqa: BLE001
            return False
    norm = lambda s: "".join(str(s).split()).replace("_", "").lower()  # noqa: E731
    try:
        return any(norm(k) == norm(name) for k in cls.__members__)
    except Exception:                                              # noqa: BLE001
        return True


def _spec_tech_sets(spec) -> dict:
    out = {"filter": [], "effect": [], "animation": [], "transition": []}
    for s in (spec.get("shots") or []):
        if not isinstance(s, dict):
            continue
        vis = s.get("visual") if isinstance(s.get("visual"), dict) else {}
        for slot in ("filter", "effect"):
            v = str(vis.get(slot) or "").strip()
            if v and v not in out[slot]:
                out[slot].append(v)
        # 动画：新承载位三槽 + 旧单值写法，都算进 animation（调性族判据用）
        anim_vals = []
        anim = vis.get("anim")
        if isinstance(anim, dict):
            anim_vals = [str(anim.get(k) or "").strip() for k in ("intro", "outro", "group")]
        else:
            anim_vals = [str(vis.get("animation") or "").strip()]
        for v in anim_vals:
            if v and v not in out["animation"]:
                out["animation"].append(v)
        to = str(vis.get("transition_out") or "").strip()
        if to and to.lower() not in _HARD_CUT_NAMES and to not in out["transition"]:
            out["transition"].append(to)
    return out


def _draft_duration_s(content) -> "float | None":
    dur = _spec_number((content or {}).get("duration"))
    return dur / 1e6 if dur and dur > 1000 else (dur if dur and dur > 0 else None)


def _segments_subdivide_shots(content, segs, shots, id2name, tol=0.2) -> bool:
    """成片段是否只是 spec 镜头的**细分**（每段都落在某个 spec 镜头的源区间内）。

    ⭐ 2026-11-11 真机（卡点片 5 轮 dry）：spec 写 8 个段落、脚本按拍点把每段细分成 20~30 格
    ⇒ 旧口径按"段数 != 镜数"每轮刷一条 spec-drift ✗。细分是合法创作，不该每次都报。
    ⛔ 只有**每一段**都能在 spec 里找到同素材、且源区间覆盖它的镜头时才沉默；
       有任何一段落在区间外 ⇒ 那是真的改了结构，照旧报。
    """
    if len(segs) <= len(shots):
        return False
    spans = []
    for seg in segs:
        name = id2name.get(str(seg.get("material_id") or ""), "")
        tr = seg.get("source_timerange") or {}
        if not name or not tr:
            return False
        try:
            a = float(tr.get("start") or 0) / 1e6
            du = float(tr.get("duration") or 0) / 1e6
        except (TypeError, ValueError):
            return False
        if du <= 0:
            return False
        spans.append((name.lower(), a, a + du))
    for name, a, b in spans:
        hit = False
        for sh in shots:
            if str(sh.get("material") or "").strip().lower() != name:
                continue
            lo = _spec_number(sh.get("src_in"))
            hi = _spec_number(sh.get("src_out"))
            if lo is None or hi is None:
                continue
            if a >= lo - tol and b <= hi + tol:
                hit = True
                break
        if not hit:
            return False
    return True


def spec_draft_consistency(content, spec) -> "list[str]":
    """S5：只比可计算项，输出“spec 写 X，成片是 Y”，不判对错。

    结构口径（真草稿实测）：`tracks[].type=="video"` 的段落、`segments[].material_id`、
    `target_timerange`（微秒）、素材名在 `materials.videos[].path` 末段。
    """
    notes: "list[str]" = []
    if not isinstance(spec, dict) or not isinstance(content, dict):
        return notes
    shots = [s for s in (spec.get("shots") or []) if isinstance(s, dict)]
    id2name = _draft_material_names(content)

    # ① 镜数 vs 主视频轨段数（按拍点细分 = 合法，⛔ 不报）
    segs = _draft_main_video_segments(content)
    all_video = _draft_track_segments(content, "video")
    extra_video = max(0, len(all_video) - len(segs))
    if segs and shots:
        if len(segs) != len(shots) and not _segments_subdivide_shots(
                content, segs, shots, id2name):
            # 2026-11-18 四宫格真机：主轨 7 段 + 叠加 3 段 / spec 10 镜。
            # 仍报（源区间也有漂移），但把叠加段数说清楚，别让模型误读成单轨漏镜。
            tail = f"＋叠加 {extra_video} 段" if extra_video else ""
            msg = f"spec 写 {len(shots)} 镜，成片主视频轨 {len(segs)} 段{tail}"
            if extra_video and len(segs) < len(shots):
                msg += ("；若多出的段是画中画/分屏，请在 spec 用 shots[].layers 表示"
                        "（⛔ 不要当主轨 shot），并用 add_spec_layers(draft) 落轨")
            notes.append(msg)

    # ①b spec 声明的画面层是否真的落到叠加轨（只报数，不判对错）
    spec_visual_layers = sum(
        1 for s in shots if isinstance(s.get("layers"), list)
        for layer in s["layers"]
        if isinstance(layer, dict) and layer.get("type") in ("pip", "split"))
    if spec_visual_layers and extra_video < spec_visual_layers:
        notes.append(f"spec 写 {spec_visual_layers} 个画面层，成片叠加轨 {extra_video} 段"
                     "（层未全部执行）")

    # ② 时长（容差复用 OUTPUT_DURATION_TOL_US）
    g = spec.get("globals") if isinstance(spec.get("globals"), dict) else {}
    spec_dur = _spec_number(g.get("duration_s"))
    draft_dur = _draft_duration_s(content)
    if spec_dur and draft_dur:
        diff = abs(spec_dur - draft_dur)
        if diff * 1e6 > OUTPUT_DURATION_TOL_US:
            notes.append(f"spec duration_s={spec_dur:.2f}s，成片 {draft_dur:.2f}s（差 {diff:.2f}s）")

    # ③ 文字条数
    spec_texts = sum(len(s.get("text") or []) for s in shots if isinstance(s.get("text"), list))
    draft_texts = len(_draft_track_segments(content, "text"))
    if spec_texts or draft_texts:
        if spec_texts != draft_texts:
            notes.append(f"spec 写 {spec_texts} 条文字，成片文字轨 {draft_texts} 条")

    # ④ 素材集合：spec 的 shots 只对应主视频轨 ⇒
    #    「多用了」只比主轨（宫格/画中画/回忆墙的叠加素材是构图，不算漂移）；
    #    「没出现」仍查所有视频轨（spec 点名的素材挂在叠加轨也算用过）。
    video_segs = _draft_track_segments(content, "video")
    if video_segs:
        all_mats = {id2name.get(str(s.get("material_id") or ""), "") for s in video_segs}
        all_mats.discard("")
        main_mats = {id2name.get(str(s.get("material_id") or ""), "")
                     for s in _draft_main_video_segments(content)}
        main_mats.discard("")
        spec_mats = {str(s.get("material") or "").strip() for s in shots if str(s.get("material") or "").strip()}
        extra = {n for n in main_mats if n.lower() not in {x.lower() for x in spec_mats}}
        missing = {n for n in spec_mats if n.lower() not in {x.lower() for x in all_mats}}
        if extra:
            notes.append(f"成片多用了 spec 外的素材：{'、'.join(sorted(extra))}")
        if missing:
            notes.append(f"spec 里的素材没在成片出现：{'、'.join(sorted(missing))}")

    # ⑤ 滤镜/特效/转场名字集合（动画改按角色比，见下）
    spec_sets = _spec_tech_sets(spec)
    draft_sets = _draft_tech_sets(content)
    labels = {"filter": "滤镜", "effect": "特效", "transition": "转场"}
    for key, label in labels.items():
        a, b = spec_sets[key], draft_sets[key]
        if not a and not b:
            continue
        if {x.lower() for x in a} != {x.lower() for x in b}:
            notes.append(f"{label}：spec 写 {'、'.join(a) or '无'}，成片是 {'、'.join(b) or '无'}")

    # ⑤b 动画按**角色**对照（2026-11-13）：入场/出场/组合/文字三类各自比 ——
    #    旧口径并成一个集合 ⇒ spec 写"渐显"、脚本多挂一个出场也报 drift（做了反而挨警告）✗。
    spec_roles = _spec_anim_roles(spec)
    draft_roles = _draft_anim_roles(content)
    for key, label in _ANIM_ROLE_LABEL.items():
        a, b = spec_roles[key], draft_roles[key]
        if not a and not b:
            continue
        if {x.lower() for x in a} != {x.lower() for x in b}:
            notes.append(f"{label}：spec 写 {'、'.join(a) or '无'}，成片是 {'、'.join(b) or '无'}")

    # ⑤c 蒙版 / 变速 / 淡入淡出：优先**逐镜**对照（2026-11-13 #3）——
    #    集合口径分不清"蒙版挂错镜"（名字集合相等 ⇒ 静默通过）✗；逐段映射不了才退回集合口径。
    per_shot = _per_shot_visual_drift(content, segs, shots) if (segs and shots) else None
    if per_shot is not None:
        notes.extend(per_shot)
    else:
        spec_masks, draft_mask_names = _spec_masks(spec), _draft_masks(content)
        if spec_masks and {x.lower() for x in spec_masks} != {x.lower() for x in draft_mask_names}:
            notes.append(f"蒙版：spec 写 {'、'.join(spec_masks) or '无'}，"
                         f"成片是 {'、'.join(draft_mask_names) or '无'}")
        spec_speeds, draft_speed_vals = _spec_speeds(spec), _draft_speeds(content)
        if spec_speeds and set(spec_speeds) != set(draft_speed_vals):
            notes.append(f"变速：spec 写 {'、'.join(f'{v:g}×' for v in spec_speeds)}，"
                         f"成片是 {'、'.join(f'{v:g}×' for v in draft_speed_vals) or '1×'}")
        spec_fades, draft_fade_pairs = _spec_fades(spec), _draft_fades(content)
        if spec_fades and set(spec_fades) != set(draft_fade_pairs):
            fmt = lambda pairs: "、".join(f"in={a:g}s/out={b:g}s" for a, b in pairs) or "无"  # noqa: E731
            notes.append(f"淡入淡出：spec 写 {fmt(spec_fades)}，成片是 {fmt(draft_fade_pairs)}")

    # ⑥ BGM
    bgm = g.get("bgm") if isinstance(g.get("bgm"), dict) else {}
    bgm_mode = str(bgm.get("mode") or "").strip().lower()
    bgm_name = str(bgm.get("file") or "").strip()
    aud_names = []
    for seg in _draft_track_segments(content, "audio"):
        n = id2name.get(str(seg.get("material_id") or ""))
        if n and n not in aud_names:
            aud_names.append(n)
    if bgm_mode == "material":
        # ⭐ 2026-11-11：素材音轨会在运行期抽成临时 wav（名字与源素材无关）⇒ 名字对不上是**预期**，
        #    只报"成片根本没有音频轨"这一种真实偏离。
        if bgm_name and not aud_names:
            notes.append(f"BGM：spec 写素材音轨 \"{bgm_name}\"，成片没有音频轨")
    elif bgm_name:
        if bgm_name not in aud_names:
            notes.append(f"BGM：spec 写 \"{bgm_name}\"，成片音频轨是 {'、'.join(aud_names) or '无'}")
    elif aud_names:
        notes.append(f"BGM：spec 没写，成片音频轨是 {'、'.join(aud_names)}")

    return notes


def spec_report_fields(spec) -> dict:
    """`[AJ] spec` 行的字段（只报数，不判好坏）。"""
    if not isinstance(spec, dict):
        return {"shots": 0, "duration": "-", "canvas": "-", "bgm": "-", "unknowns": 0}
    g = spec.get("globals") if isinstance(spec.get("globals"), dict) else {}
    canvas = g.get("canvas") if isinstance(g.get("canvas"), dict) else {}
    bgm = g.get("bgm") if isinstance(g.get("bgm"), dict) else {}
    dur = _spec_number(g.get("duration_s"))
    return {
        "shots": len([s for s in (spec.get("shots") or []) if isinstance(s, dict)]),
        "duration": f"{dur:g}s" if dur else "-",
        "canvas": (f"{canvas.get('width')}x{canvas.get('height')}"
                   if canvas.get("width") and canvas.get("height") else "-"),
        "bgm": str(bgm.get("file") or "-") if bgm else "-",
        "unknowns": len(spec.get("unknowns") or []),
    }


ALL_CHECKS = [assert_no_dangling, assert_no_empty_segments]