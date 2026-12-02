#!/usr/bin/env python3
"""aj_rescan.py —— 素材**增量补扫**：让模型能主动取到最新事实（§23.92）。

现场（用户亲历，2026-10-22）：AJ 启动**之后**用户往素材夹里放进 `test.mp4`，模型要识别高光时
**抛了一个选择题** —— 「用调用方探针的预扫描事实（不含 test.mp4）」还是「我用剪映自带 ffmpeg
现算一遍」？而它自己都说了这两条路的算法与结果**完全相同**，差别只是「数据从哪来」。
根因**不在模型爱问**：
  · `AJ_FACTS` / `AGENTS.md` 摘要是**每个会话读一次**的 ⇒ 事实文件**就算被刷新，当前会话也看不见**；
  · 于是模型手里根本没有「启动后的最新事实」，只能自己现算（白烧一轮 ffmpeg）或问用户。
⇒ 修法 = 给模型一个**能主动取最新事实**的工具（本文件）：调用它 ⇒ 调用方**增量补扫**
  （只扫「新的 / 变了的」，判据 = **绝对路径 + 字节数 + mtime** —— 与 V2 帧缓存的指纹
  `aj_probe.frame_fingerprint` **同源同一个函数**），并把结果**按 `AJ_FACTS.materials[i]`
  的同一结构**打印回去（不造第二套字段名）。
⇒ 素材夹变更监听（调用方侧 `src/main/materials-watch.ts`）是**第二层**：让**下一个会话**的摘要
  也是新鲜的（解决「感知悄悄过期」）。两层都在，才是「素材感知不过期」。

⛔ 判据一个字都不重写：气质指标 / V1 曲线 / 高光窗口 / 静音段 / 关键帧缓存口径**全部直接调用
   `aj_probe.probe`**（本文件只做「挑哪些要扫」+「把结果并回事实」这两件新事）。
⛔ 不做全量重扫：入参只要一条素材，就只探测那一条（除 `--all` / `--in` 明确要求）。

用法（在 Skill 目录下运行；也可写绝对路径）：
    python scripts/aj_rescan.py <素材路径…> [--in <素材夹>] [--all]

选项：
  --facts <X.json>    事实文件（默认取 `$env:AJ_FACTS`）
  --agents <X.md>     摘要文件（给了就**走现有渲染路径**刷新它的 AJ-PERCEPTION 区块）
  --all               全部已知素材（事实里已有的、且文件仍然在的）
  --in <目录>         素材夹（调用方监听用）：该目录**一层**重新列一遍（口径同 aj_probe.collect），
                      只扫新的/变了的；**已从素材夹消失**的条目从事实里去掉；
                      ⭐ 同时**切换素材夹**：别处的条目移出事实（事实只描述一个夹子），
                      并把 `materials_dir` 写进事实（调用方据此跟随，不再拿旧工作区覆盖）
                      ⚠️ 唯一的位置参数是目录时，等同于给了 `--in`
  --max-new N         本轮最多**新扫**多少条（0=不限；调用方监听传 12，兜住「大量文件同时变化」）
  --deps <ok|...>     --deps-reason <...>   透传摘要渲染（与 aj_probe 同一套）
  --json              额外打印合并后的**完整**事实 JSON
  --no-write          只打印，不写任何文件（干跑 / 验收用）

返回（stdout，都可 grep）：
  `[RESCAN] 目标 N 条 · 新扫 a 条 · 复用 b 条 · 新扫 Xms · 复用 Yms`   ← 成本账
  `[RESCAN] 复用 <名>（指纹未变：…）` / `[RESCAN] 新扫 <名>（新增 | 指纹变化）· <Xms>`
  `[RESCAN-FACTS <名>]` + 紧随其后的 JSON（**就是 `AJ_FACTS.materials[i]` 那一份**）
  `[RESCAN] facts …` / `[RESCAN] summary OK …` / `[RESCAN] pending=N`
"""
import json
import os
import subprocess
import sys
# ⭐ §23.148（第二十轮真机 ✗）：**强制 stdout/stderr 用 UTF-8** —— 乱码是本项目最贵的隐性成本 ✓
#    真机 trace：模型打印中文枚举/素材名时控制台按 GBK 解 ⇒ **一片乱码** ⇒ 它判定"数据不可信"
#    ⇒ 改用"写文件再读回来"多花 2 步 ✗，同一次运行里还多跑了 4 次重复探测 ✗；
#    更糟的一种是 `UnicodeEncodeError: 'gbk' codec can't encode character` ⇒ **整轮失败** ✗。
#    ⇒ 我们自己这层先兜住 ✓（模板是 `runpy` **同进程**执行的 ✓ 所以这一句同时管住模板里的 print ✓）。
try:                                                        # noqa: SIM105
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                           # noqa: BLE001
    pass
import time

# 别在随包目录里留 __pycache__（verify-aj-lib.mjs 只许那 6 个 .py）
sys.dont_write_bytecode = True
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aj_env      # noqa: E402
import aj_checks   # noqa: E402  ← §5 分级器（纯函数）
import aj_probe    # noqa: E402

# 只有这几种扩展名算素材（口径与 aj_probe.collect 完全一致，⛔ 不另立一张表）
MEDIA_EXT = aj_probe.VIDEO_EXT | aj_probe.AUDIO_EXT | aj_probe.IMAGE_EXT
NOTES_MAX = 20          # 事实里的 notes 上限（老 notes 会带过来，别让它无限长）


# ── 事实文件的读 / 键 ────────────────────────────────────────────────────────

def load_facts(path) -> dict:
    """读事实文件。不存在 / 不是 JSON / 不是对象 ⇒ **空事实**（首次运行是正常情形，不是错误）。"""
    if not path:
        return {}
    try:
        raw = json.loads(Path(str(path)).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def facts_path_from_env() -> str:
    return (os.environ.get("AJ_FACTS") or "").strip()


def key_of(path) -> str:
    """判等键 = **绝对路径**（`resolve()`）的小写形式（Windows 大小写不敏感）。"""
    try:
        return os.path.normcase(str(Path(str(path)).resolve()))
    except OSError:
        return os.path.normcase(str(path))


def entry_key(entry: dict) -> str:
    """事实条目的判等键：有指纹就用**指纹里的路径**（它是 resolve 过的），否则退回 `path`。"""
    fp = entry.get("fingerprint")
    if isinstance(fp, dict) and fp.get("path"):
        return os.path.normcase(str(fp["path"]))
    if entry.get("path"):
        return key_of(entry["path"])
    if entry.get("name"):
        return os.path.normcase(str(entry["name"]))       # 最老的事实只有 name（按名字兜底）
    return ""


def known_index(facts: dict) -> dict:
    """`{判等键: 事实条目}`。条目**没有指纹**也算「已知」—— 只是判不出「有没有变」⇒ 要扫一次。"""
    out = {}
    for entry in facts.get("materials") or []:
        if not isinstance(entry, dict):
            continue
        key = entry_key(entry)
        if key:
            out.setdefault(key, entry)
    return out


def same_fingerprint(entry: dict, fp: dict) -> bool:
    """「未变化」判据：**绝对路径 + 字节数 + mtime(ns)** 三者全等（复用 V2 帧缓存那套）。"""
    old = entry.get("fingerprint")
    if not isinstance(old, dict) or not fp:
        return False
    return (os.path.normcase(str(old.get("path") or "")) == os.path.normcase(str(fp.get("path") or ""))
            and int(old.get("size") or -1) == int(fp.get("size") or -2)
            and int(old.get("mtime_ns") or -1) == int(fp.get("mtime_ns") or -2))


# ── 「挑哪些要扫」——纯逻辑，可单测 ───────────────────────────────────────────

def classify(targets, known: dict) -> "list[tuple[str, str, dict | None]]":
    """把目标分成三类：`(路径, 判据, 旧条目|None)`，判据 = `reuse` / `new` / `changed` / `unknown`。

    · `reuse`  —— 路径已知**且**指纹（路径+字节数+mtime）完全相等 ⇒ **一个 ffmpeg 都不跑**；
    · `new`    —— 这个路径不在事实里（用户刚放进去的素材）；
    · `changed`—— 路径在、指纹变了（同名不同内容 / 就地重导）；
    · `unknown`—— 路径在、但老事实**没有指纹**（改动前写的事实）⇒ 判不出，**扫一次**（自愈）。
    """
    out = []
    for path in targets:
        key = key_of(path)
        entry = known.get(key)
        if entry is None:
            out.append((str(path), "new", None))
            continue
        if not isinstance(entry.get("fingerprint"), dict):
            # 老事实（改动前写的，没有指纹）⇒ **判不出**有没有变 ⇒ 扫一次自愈
            # （⛔ 不装作"没变"：宁可多扫一条，也不许拿旧事实冒充新素材）
            out.append((str(path), "unknown", entry))
            continue
        try:
            fp = aj_probe.frame_fingerprint(path)
        except OSError:
            out.append((str(path), "changed", entry))
            continue
        out.append((str(path), "reuse" if same_fingerprint(entry, fp) else "changed", entry))
    return out


def dir_scope(entry: dict, in_dir: str) -> bool:
    """条目是不是**就在这个素材夹一层里**（只有这类条目才受「消失 ⇒ 删掉」的约束）。"""
    path = entry.get("fingerprint", {}).get("path") if isinstance(entry.get("fingerprint"), dict) else None
    path = path or entry.get("path") or ""
    if not path:
        return False
    return os.path.normcase(os.path.dirname(str(path))) == os.path.normcase(str(Path(in_dir).resolve()))


def _dedupe(paths) -> "list[str]":
    seen, out = set(), []
    for p in paths:
        key = key_of(p)
        if key in seen:
            continue
        seen.add(key)
        out.append(str(p))
    return out


def collect_targets(args, facts, all_=False, in_dir="") -> "tuple[list[str], list[str]]":
    """目标清单 = 位置参数（目录只取一层，走 aj_probe.collect）∪ `--all` ∪ `--in 目录`。

    返回 `(目标, 说明)`；说明是**给人看的事实**（例如「--in 目录不存在」），⛔ 不抛异常。
    """
    notes, targets = [], []
    if args:
        targets += [str(p) for p in aj_probe.collect(args)]
    if all_:
        for entry in facts.get("materials") or []:
            if not isinstance(entry, dict):
                continue
            path = entry.get("path") or (entry.get("fingerprint") or {}).get("path")
            if path and Path(str(path)).is_file():
                targets.append(str(path))
    if in_dir:
        if Path(in_dir).is_dir():
            targets += [str(p) for p in aj_probe.collect([in_dir])]
        else:
            notes.append(f"--in 目录不存在或读不到：{in_dir}")
    return _dedupe(targets), notes


def drop_vanished(materials, in_dir: str) -> "tuple[list, list]":
    """`--in` 模式：素材夹里**已经不在**的条目从事实里去掉（否则事实永远留着删掉的素材）。"""
    if not in_dir:
        return list(materials), []
    present = {key_of(p) for p in aj_probe.collect([in_dir])} if Path(in_dir).is_dir() else set()
    kept, dropped = [], []
    for entry in materials:
        if isinstance(entry, dict) and dir_scope(entry, in_dir) and entry_key(entry) not in present:
            dropped.append(entry.get("name") or entry.get("path") or "?")
            continue
        kept.append(entry)
    return kept, dropped


# ── 增量补扫 ─────────────────────────────────────────────────────────────────

def with_duration_s(entry: dict) -> dict:
    """老条目（§23.111 之前写的）没有 `duration_s` ⇒ 按 `duration`（微秒）**如实补一个**。

    ⛔ 只补这一个键、⛔ 不重扫、⛔ 不动任何别的字段：老事实里的数字就是原来那份数字，
       补出来的秒数是从同一个数字除 1e6 得来的（可复现，不是猜的）。
    ⚠️ 为什么补：`materials[].duration` 是**微秒**、`duration_s` 是**秒** —— 两个字段并排摆着，
       单位错的可能性才真正消掉（§23.110 的 22 步单位考古）。
    """
    if not isinstance(entry, dict) or "duration_s" in entry:
        return entry
    dur = entry.get("duration")
    if dur is None:
        return entry
    try:
        out = dict(entry)
        out["duration_s"] = round(float(dur) / 1_000_000, 3)
        return out
    except (TypeError, ValueError):
        return entry


def rescan(targets, known: dict, materials, max_new=0, facts_path="") -> dict:
    """对目标做增量补扫，返回结果账（**纯函数之外只依赖 aj_probe.probe**）。

    `materials` 是**当前事实里的全部条目**（保持原顺序）；返回值里 `materials` 是合并后的新清单。
    ⛔ 只有 `new` / `changed` / `unknown` 才真的探测；`reuse` 直接沿用旧条目（0 次 ffmpeg）。
    ⭐ §23.101：`facts_path` **一路传给 `aj_probe.probe`** ⇒ 新抽的关键帧落在**与事实同一个 home**
       下的 `aj-frames/`（原来只看 `$DSH_HOME` ⇒ 事实在 A home、帧在 B home 的死链）。
    """
    plan = classify(targets, known)
    reuse = [(p, e) for p, why, e in plan if why == "reuse"]
    scan = [(p, why) for p, why, _e in plan if why != "reuse"]
    missing = [p for p, _why in scan if not Path(p).is_file()]
    scan = [(p, why) for p, why in scan if Path(p).is_file()]
    pending = scan[max_new:] if max_new and len(scan) > max_new else []
    scan = scan[:max_new] if max_new else scan

    fresh, notes, per_ms = {}, [], {}
    scan_wall_ms = 0
    for path, why in scan:
        # ⛔ 一条一条地探测：这样「单条耗时」是**真的单条感知耗时**（可直接与 aj_probe 单跑对照），
        #    而不是被 N 条摊薄的平均值 —— 成本账必须能对得上，不许好看。
        started = time.time()
        try:
            res = aj_probe.probe([path], facts_path=facts_path)   # 现有口径：气质+曲线+高光+静音段+关键帧缓存
        except Exception as exc:                  # noqa: BLE001
            notes.append(f"{Path(path).name}: 补扫失败 {type(exc).__name__}: {exc}")
            per_ms[path] = int((time.time() - started) * 1000)
            continue
        per_ms[path] = int((time.time() - started) * 1000)
        scan_wall_ms += per_ms[path]
        notes += [str(n) for n in (res.get("notes") or [])]
        items = res.get("materials") or []
        if not items:
            notes.append(f"{Path(path).name}: 补扫没有产出条目（{why}）")
            continue
        entry = items[0]
        # ⭐ 2026-11-07 真机（坏文件当素材夹）：伪装头损坏的 `fake.png` 以 **0×0 / 0.0s** 进了事实，
        #    `warnings` 还是 None ⇒ 模型只能凭肉眼发现"这是个空记录"✗。像素与时长都读不出 ⇒ 视同扫描失败。
        if not entry.get("width") and not entry.get("height") and not entry.get("duration"):
            notes.append(f"{Path(path).name}: 像素与时长都读不出（0×0）⇒ 不进事实")
            continue
        entry["rescan_reason"] = why               # 审计：这条为什么被重扫（new/changed/unknown）
        fresh[key_of(path)] = entry
    reuse_ms = 0

    # ⛔ 顺序纪律：**原有条目一个位置都不动**（模型按顺序读事实，别让补扫把它们重排）；
    #    只有「事实里没有的新素材」追加在末尾，并按名字排序（同一批新素材的顺序可复现）。
    merged, replaced = [], set()
    for entry in materials:
        key = entry_key(entry)
        if key in fresh:
            merged.append(fresh[key])
            replaced.add(key)
        else:
            merged.append(with_duration_s(entry))
    merged += [fresh[k] for k in sorted(fresh, key=lambda k: str(fresh[k].get("name") or ""))
               if k not in replaced]

    return {
        "materials": merged,
        "reuse": reuse,
        "reuse_ms": reuse_ms,
        "scanned": [(p, why, per_ms.get(p, 0)) for p, why in scan if key_of(p) in fresh],
        "scan_wall_ms": scan_wall_ms,
        "scan_failed": [(p, why) for p, why in scan if key_of(p) not in fresh],
        "missing": missing,
        "pending": [p for p, _why in pending],
        "notes": notes,
    }


def recompute(facts: dict, materials, notes, bgm=None) -> dict:
    """并回事实：**保留原有未知顶层键**（例如调用方/别处写的 `canvas`），只更新已知那几个。"""
    total = sum(float(m.get("duration") or 0) for m in materials if isinstance(m, dict)) / 1_000_000
    out = dict(facts)
    out["materials"] = materials
    out["count"] = len(materials)
    out["total_seconds"] = round(total, 3)
    # ── §5 分级器（2026-10-22）：素材一变，**素材侧档位必须跟着重算** ────────────────
    # ⛔ 这正是 §23.92 那一族缺陷（"事实会悄悄过期"）在分级器上的同构形态：只并素材、不并档位，
    #    下一轮就会拿着旧档位做决策（补扫进 10 个新素材却还写着 T0 候选）。
    out["grade"] = aj_checks.grade_materials(materials)
    old_notes = [str(n) for n in (facts.get("notes") or [])]
    merged_notes = []
    for n in list(notes) + old_notes:              # 新 notes 在前，去重、截断
        if n and n not in merged_notes:
            merged_notes.append(n)
    out["notes"] = merged_notes[:NOTES_MAX]
    if "local_bgm" in facts:
        # ⛔ BGM 名单来自**剪映缓存**（不是素材夹文件），监听素材夹时**不重发现**（省 30ms×N，
        #    也与「只扫该素材所需的东西」一致）；事实里没有才补一次。
        out["local_bgm"] = facts["local_bgm"]
    elif bgm is not None:
        obtained = aj_probe.facts_for_script({"local_bgm": bgm}).get("local_bgm")
        if obtained:
            out["local_bgm"] = obtained
    # ⭐ L1 欠账：口播汇总键随素材一起重算（`speech_minutes` / `speech_material_count`）。
    #    ⛔ 先删后写：素材被换掉/删掉后语音没了 ⇒ 汇总键必须**跟着消失**，
    #    否则事实里会留着上一批素材的口播时长（"旧结论冒充新事实"那一族缺陷）。
    for _key in ("speech_minutes", "speech_material_count"):
        out.pop(_key, None)
    out.update(aj_checks.speech_totals(materials))
    return out


def summary_res(facts: dict) -> dict:
    """给 `aj_probe.render_summary` 的结果字典（**同一套渲染路径**，⛔ 不另写一份摘要）。"""
    bgm = facts.get("local_bgm")
    return {
        "materials": facts.get("materials") or [],
        "total_seconds": facts.get("total_seconds"),
        "count": facts.get("count"),
        "notes": facts.get("notes") or [],
        "local_bgm": {"songs": (bgm or {}).get("songs") or [],
                      "beats": (bgm or {}).get("beats") or []} if isinstance(bgm, dict) else None,
    }


def run(targets, facts=None, facts_path="", agents_path="", in_dir="", max_new=0,
        all_=False, deps="ok", deps_reason="", write=True) -> dict:
    """一次完整的增量补扫（**可被回归直接调用**，不依赖命令行）。

    返回账本：`{}` 里的每个数字都会进 stdout 的 `[RESCAN]` 行（成本账要能被复核）。
    """
    facts = facts if facts is not None else load_facts(facts_path)
    materials, dropped = drop_vanished([m for m in (facts.get("materials") or [])
                                        if isinstance(m, dict)], in_dir)
    # ⭐ 切换素材夹（2026-11-03 真机 §23.204）：事实描述的是**一个**素材夹（AGENTS 摘要的"目录"只有一行）。
    #    `--in X` 必须**切过去**，⛔ 不能把别的目录的条目留在事实里 —— 否则 selects/画幅/节拍检查
    #    都在拿"两个夹子的混合物"判（真机：小崽 14 + 旅游 25 ⇒ 播报 43 条、检查点名小宝视频）。
    switched_out = []
    if in_dir:
        kept = []
        for entry in materials:
            if dir_scope(entry, in_dir):
                kept.append(entry)
            else:
                switched_out.append(str(entry.get("name") or entry.get("path") or "?"))
        materials = kept
    known = known_index(facts)
    targets, target_notes = collect_targets(targets, facts, all_=all_, in_dir=in_dir)
    result = rescan(targets, known, materials, max_new=max_new, facts_path=facts_path)
    notes = target_notes + result["notes"]
    if dropped:
        notes.append(f"已从事实里去掉 {len(dropped)} 条素材夹里不再存在的素材：{'、'.join(dropped[:5])}")
    if switched_out:
        notes.append(f"已把 {len(switched_out)} 条不属于本素材夹的素材移出事实（切换素材夹："
                     f"{Path(in_dir).resolve()}）")
    bgm = None if "local_bgm" in facts else aj_probe.discover_cached_bgm()
    merged = recompute(facts, result["materials"], notes, bgm=bgm)
    # ⭐ 事实自报素材夹（调用方据此判断"模型已经把事实切到哪个夹子"，不再拿旧工作区覆盖它）
    if in_dir:
        merged["materials_dir"] = str(Path(in_dir).resolve())
    out = dict(result)
    out["facts"] = merged
    out["targets"] = targets
    out["dropped"] = dropped
    out["switched_out"] = switched_out
    out["written"] = False
    out["summary_msg"] = ""
    if write and facts_path:
        # ⛔ 事实是给模型脚本用 json.load(encoding="utf-8") 读的 ⇒ **不写 BOM**
        #（2026-11-27 真机：BOM 让模型脚本 json.load 必炸，白跑 1 步）
        aj_probe.atomic_write_text(facts_path, json.dumps(merged, ensure_ascii=False, indent=1))
        out["written"] = True
        out["facts_bytes"] = Path(facts_path).stat().st_size
    if write and agents_path:
        res = summary_res(merged)
        block = aj_probe.render_summary(
            res,
            materials_dir=str(Path(in_dir).resolve()) if in_dir else "",
            deps=deps, deps_reason=deps_reason)
        ok, msg = aj_probe.write_summary(agents_path, block)
        out["summary_msg"] = f"{'OK' if ok else 'ERROR'} {msg}"
        out["summary_ok"] = ok
    return out


# ── ⭐ §23.152 语音感知（ASR）调度：预算 ＋ 串行 ＋ 熔断 ＋ 许可 ────────────────────────
# 为什么单独一条子命令、而不是塞进 `run()` 的补扫链：
#   ① 补扫链是**零成本**的（本地 ffmpeg）；语音是**联网 + 排队**的（服务端信号量只有 2），
#      两者的失败面、预算、开关完全不同 ⇒ 混在一起会让"素材没变"时也去联网。
#   ② 触发时机必须是「**已有许可** 且 **--grade 之后**」：启动期感知**通常还没有工作区**，
#      更没有用户原话与许可 ⇒ 那里上传就是无许可上传（见档案 §23.151 ③）。
# 纪律：⛔ 并发（信号量 2，自己并发只会把自己排满）· ⛔ 429 当失败（要退避）· ⛔ 越过 900s 探针锁龄
#   （会被第二个进程抢锁重扫）⇒ 墙钟保险丝 720s，超了就用已得的部分。

def _asr_flag_ok(raw) -> bool:
    """按"显式关闭"语义解析开关值：`no/false/0/off` ⇒ 关，其余真值 ⇒ 开。

    ⛔ 这里曾经写的是 `bool((cfg or {}).get(...))` —— 字符串 `"no"` 在 Python 里是**真值**
    ⇒ 用户配置明明写着 `"no"`，语音照样上传（2026-11-01 在用户本机核对出来的真事）。
    开关解析必须显式认字面量，⛔ 不能靠 `bool()`。
    """
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() not in ("no", "false", "0", "off")


def asr_permission(facts_path: str, freeze: "dict | None" = None) -> "tuple[bool, str]":
    """语音许可判定：冻结档 > 调用方配置 > **默认开启**。

    ⭐ 2026-11-01 用户裁决：个人自用工具、识别服务是自建的（同一台服务器、不走 https）
    ⇒ **取消"开启许可"这一步**，只保留一个**显式关闭**的开关（写 `no`/`false`/`0`/`off`）。
    缺键、缺文件、旧配置没有这个键 ⇒ 一律**开**（`default=yes`）。
    ⛔ 唯一例外：配置存在但**读不动** ⇒ 仍按关处理（损坏的配置不该悄悄上传）。
    """
    fz = freeze if isinstance(freeze, dict) else aj_checks.load_freeze(
        aj_checks.grade_freeze_path(facts_path))
    raw = fz.get("allow_network_asr")
    if raw is not None:
        ok = _asr_flag_ok(raw)
        return ok, f"freeze={'yes' if ok else 'no'}"
    cfg_path = aj_env.config_path(facts_path) if facts_path else None
    if cfg_path and cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except Exception:                                         # noqa: BLE001
            return False, "config=unreadable"
        raw = (cfg or {}).get("allow_network_asr")
        if raw is None:
            return True, "default=yes"
        ok = _asr_flag_ok(raw)
        return ok, f"config={'yes' if ok else 'no'}"
    return True, "default=yes"


def speech_trigger_block(facts_path: str, facts: dict, grade: dict,
                         flags: "set[str]") -> "tuple[bool, str]":
    """触发器 B 的**拦停判据**（`--grade` 跑完之后要不要异步开跑语音）。

    返回 `(该拦, 理由)`：拦下就一个字都不上传，并在 `[SPEECH] trigger=skip reason=…` 里说清原因。
    口径（与档案 §23.151 的裁定一致）：
      · 语音被**显式关闭**（配置写 no）⇒ 拦（⛔ 不是"少传一点"）；
      · 一条有音轨的素材都没有 / 全都已有结论 ⇒ 拦（省一次毫无必要的进程）。
    ⭐ next35：档位已取消 ⇒ **不再有「T0 不跑语音」这条拦停**（用户选什么推理档都不影响识别）。
    ⭐ `AJ_NO_SPEECH_TRIGGER=1`：环境级总闸（回归/离线场景用，⛔ 不写进用户配置 —— 会变成第三个开关）。
    """
    if "--no-speech-trigger" in flags:
        return True, "flag=no-speech-trigger"
    if str(os.environ.get("AJ_NO_SPEECH_TRIGGER") or "").strip().lower() in ("1", "yes", "true", "on"):
        return True, "env=AJ_NO_SPEECH_TRIGGER"
    if not speech_targets(facts, 0)[0]:
        return True, "no-audio-material（一条有音轨的素材都没有）"
    ok, why = asr_permission(facts_path)
    if not ok:
        return True, f"permission({why}) ⇒ 0 请求"
    if not speech_pending(facts, facts_path):
        return True, "no-pending（都已有语音结论，含'纯音乐/无音轨'）"
    return False, ""


def speech_targets(facts: dict, budget_s: float = 0.0) -> "tuple[list[dict], list[dict]]":
    """按计划 §6.1.3 的口径挑目标：**先排除必然没语音的**，再按**时长从长到短**发满预算。

    返回 `(选中, 超预算未识别)`；两边都是 facts 里的素材字典（**同一个对象**，改它就是改 facts）。
    """
    picked, skipped = [], []
    used = 0.0
    cands = []
    for m in (facts.get("materials") or []):
        if not isinstance(m, dict):
            continue
        if m.get("kind") not in ("video", "audio"):
            continue                                   # 图片没有音轨，直接不看
        if m.get("no_audio") or aj_probe._is_silent(m):
            continue                                   # ① 必然没语音：0 请求（不是失败）
        cands.append(m)
    cands.sort(key=lambda m: -(float(m.get("duration_s") or 0)))
    for m in cands:
        d = float(m.get("duration_s") or 0)
        if budget_s and used + d > budget_s:
            skipped.append(m)
            continue
        picked.append(m)
        used += d
    return picked, skipped


def speech_pending(facts: dict, facts_path: str = "") -> "list[dict]":
    """哪些素材**还没有**语音结果、需要跑（缓存里已经有结论的不算 —— 空结果也是结论）。

    ⚠️ `facts_path` **必须**传：缓存目录是「与事实文件**同一个 home**」的 `aj-speech/`
    （§23.101 的教训：目录算错那次，模型拿着 A 的帧去说 B 的画面）。实测踩过：这里漏传 ⇒
    去默认 home 找缓存 ⇒ 永远"看起来都没跑过" ⇒ 每轮 `--grade` 都白起一个进程。
    """
    picked, _ = speech_targets(facts, 0)
    out = []
    for m in picked:
        if m.get("speech"):                       # 事实里已有（哪怕是 `no-audio`/空）⇒ 不用跑
            continue
        try:
            root = aj_probe.speech_root(facts_path)
            key = aj_probe.speech_cache_key(m.get("path") or "")
            if (root / f"{key}.json").exists() and (root / f"{key}.srt").exists():
                continue                          # 缓存命中 ⇒ 下一轮读事实即可
        except Exception:                         # noqa: BLE001
            pass
        out.append(m)
    return out


def spawn_speech_detached(facts_path: str) -> str:
    """**异步**开跑 `--speech`（触发器 B）：⛔ 不让需求期的 `--grade` 等它。

    为什么 detached 而不是同步：`大样片.mp4` 实测 **36 s**、素材夹一多就上分钟级；
    而 `--grade` 是模型**每一步都在等**的那一次调用 ⇒ 同步等于把整轮的第一次交互拖住。
    ⛔ 代价与对策：detached 之后本轮**看不到**语音结果 —— 所以：
      · 许可关闭 / T0 / 没音轨 ⇒ 干脆不 spawn（一行说明）；
      · 走**同一把探针锁** ⇒ 与探针/重扫撞上时它自己 `skipped=probe-lock` 退出，不会互相清缓存；
      · 输出写 `aj-speech.log`（打包后没有 stdout，不留文件就永远查不出跑没跑）。
    """
    try:
        py = os.environ.get("AJ_PYTHON") or sys.executable
        root = aj_probe.speech_root(facts_path)
        root.mkdir(parents=True, exist_ok=True)
        log_path = root / "aj-speech.log"
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"        # ⛔ 别在随包目录留 __pycache__
        env["PYTHONIOENCODING"] = "utf-8"
        flags = 0
        if os.name == "nt":
            flags = 0x00000008 | 0x00000200         # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        with open(log_path, "ab") as fh:
            fh.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} spawn --speech ===\n".encode("utf-8"))
            fh.flush()
            subprocess.Popen(                              # noqa: S603
                [py, str(Path(__file__).resolve()), "--speech", "--facts", str(facts_path)],
                stdout=fh, stderr=fh, stdin=subprocess.DEVNULL,
                creationflags=flags, close_fds=True, env=env)
        return str(log_path)
    except Exception as exc:                        # noqa: BLE001
        return f"spawn-failed: {type(exc).__name__}: {exc}"


def run_speech(facts_path: str = "", agents_path: str = "", budget_s: float = 0.0,
               max_wall_s: float = 0.0, force: bool = False,
               write: bool = True) -> dict:
    """对所有够格的素材跑语音识别（串行、按预算、带墙钟保险丝），把 `speech` 并回事实。"""
    started = time.time()
    facts = load_facts(facts_path)
    picked, skipped = speech_targets(facts, budget_s or aj_probe.SPEECH_TOTAL_AUDIO_MAX_S)
    wall_until = started + (max_wall_s or 0) if max_wall_s else None
    rows, uploads, cached = [], 0, 0
    for m in picked:
        if wall_until is not None and time.time() > wall_until:
            rows.append({"name": m.get("name") or "", "note": "wall-budget", "stopped": True})
            break
        sp = aj_probe.probe_speech(m.get("path") or "", facts_path=facts_path,
                                   dur_s=m.get("duration_s"), force=force,
                                   wall_until=wall_until)
        m["speech"] = sp
        uploads += int(sp.get("uploads") or 0)
        if sp.get("cached"):
            cached += 1
        rows.append({"name": m.get("name") or "", "speech": sp})
    out = {"rows": rows, "uploads": uploads, "cached": cached,
           "picked": len(picked), "skipped": [m.get("name") for m in skipped],
           "wall_ms": int((time.time() - started) * 1000),
           "facts": facts, "written": False, "summary_msg": ""}
    if write and facts_path:
        # ⛔ 原子写；事实不写 BOM（与 `run()` 同一条：模型脚本 json.load(utf-8) 要能直接读）
        merged = recompute(facts, facts.get("materials") or [], facts.get("notes") or [],
                           bgm=facts.get("local_bgm"))
        out["facts"] = merged
        aj_probe.atomic_write_text(facts_path, json.dumps(merged, ensure_ascii=False, indent=1))
        out["written"] = True
        if agents_path:
            ok, msg = aj_probe.write_summary(
                agents_path, aj_probe.render_summary(summary_res(merged)))
            out["summary_msg"] = f"{'OK' if ok else 'ERROR'} {msg}"
    return out


def format_speech_report(out: dict) -> str:
    """`[SPEECH]` 行（ASCII 前缀，⛔ 不用 emoji）。成本账要能被复核。"""
    rows = out.get("rows") or []
    voiced = [r for r in rows if (r.get("speech") or {}).get("has_speech")]
    errors = [r for r in rows if "error" in str((r.get("speech") or {}).get("note") or "")]
    lines = [f"[SPEECH] 目标 {out.get('picked')} 条 · 有口播 {len(voiced)} 条 · "
             f"缓存命中 {out.get('cached')} 条 · 上传 {out.get('uploads')} 次 · "
             f"{out.get('wall_ms')}ms"]
    for r in rows:
        sp = r.get("speech") or {}
        if r.get("stopped"):
            lines.append(f"[SPEECH] 墙钟熔断：剩余素材本轮没识别（已得部分照用，下一轮补）")
            continue
        if sp.get("has_speech"):
            lines.append(f"[SPEECH] {r['name']} 有口播 {sp.get('speech_s', 0):.1f}s / "
                         f"{sp.get('chars', 0)} 字 / {len(sp.get('cues') or [])} 条字幕 · "
                         f"语速 {sp.get('cps', 0)} 字/秒"
                         + ("（缓存）" if sp.get("cached") else ""))
        else:
            lines.append(f"[SPEECH] {r['name']} 未识别出人声（note={sp.get('note') or '-'}）"
                         + ("（缓存）" if sp.get("cached") else ""))
    if out.get("skipped"):
        names = "、".join(str(n) for n in out["skipped"][:5])
        more = f" 等 {len(out['skipped'])} 条" if len(out["skipped"]) > 5 else ""
        lines.append(f"[SPEECH] 超出预算未识别：{names}{more}（下一轮补，⛔ 不是失败）")
    if errors:
        lines.append(f"[SPEECH] 其中 {len(errors)} 条属环境/服务问题（按画面剪，⛔ 不是片子的问题）")
    if out.get("written"):
        lines.append(f"[SPEECH] facts 已更新" + (f" · 摘要 {out['summary_msg']}"
                                               if out.get("summary_msg") else ""))
    return "\n".join(lines)


# ── CLI ──────────────────────────────────────────────────────────────────────

def format_report(out: dict, targets) -> str:
    """把账本渲染成人/模型都能读的行（ASCII 前缀，⛔ 不用 emoji：GBK 控制台会炸）。"""
    lines = [
        f"[RESCAN] 目标 {len(targets)} 条 · 新扫 {len(out['scanned'])} 条 · 复用 {len(out['reuse'])} 条 · "
        f"新扫 {out['scan_wall_ms']}ms · 复用 {out['reuse_ms']}ms（复用 = 指纹未变，0 次 ffmpeg）"
    ]
    for path, why, ms in out["scanned"]:
        lines.append(f"[RESCAN] 新扫 {Path(path).name}（{why}）· {ms}ms")
    for path, why in out["scan_failed"]:
        lines.append(f"[RESCAN] 扫描失败 {Path(path).name}（{why}）—— 事实里这条保持不变")
    for path, _entry in out["reuse"]:
        fp = (_entry.get("fingerprint") or {})
        lines.append(f"[RESCAN] 复用 {Path(path).name}（指纹未变：size={fp.get('size')} "
                     f"mtime_ns={fp.get('mtime_ns')}）· 0ms")
    for path in out["missing"]:
        lines.append(f"[RESCAN] 跳过 {path}（文件不存在）")
    for path in out["pending"]:
        lines.append(f"[RESCAN] 本轮上限外（未扫）{Path(path).name}")
    if out["pending"]:
        lines.append(f"[RESCAN] pending={len(out['pending'])} —— 再调一次 aj_rescan，或等下一轮变更")
    lines.append(f"[RESCAN] 事实里现有 {out['facts'].get('count')} 条素材 / "
                 f"总时长 {out['facts'].get('total_seconds')}s")
    if out["written"]:
        lines.append(f"[RESCAN] facts 已刷新（{out.get('facts_bytes')} B）—— 执行器会注入成 "
                     f"AJ_FACTS/AJ_BEATS")
    if out["summary_msg"]:
        lines.append(f"[RESCAN] summary {out['summary_msg']}")
    for name in out["dropped"]:
        lines.append(f"[RESCAN] 已从事实移除 {name}（素材夹里没有了）")
    if out.get("switched_out"):
        # ⛔ 只写进 facts.notes 不够（模型/人看的 stdout 里没有这句 ⇒ 切换等于没记账 ✗）
        names = "、".join(out["switched_out"][:5])
        more = f" 等 {len(out['switched_out'])} 条" if len(out["switched_out"]) > 5 else ""
        lines.append(f"[RESCAN] 已把 {len(out['switched_out'])} 条不属于本素材夹的素材移出事实："
                     f"{names}{more}（切换素材夹：{out['facts'].get('materials_dir') or '-'}）")
    lines.append(f"[RESCAN] 说明：本次只探测上面「新扫」列出的素材，未变的一条都没重跑")
    return "\n".join(lines)


def facts_block(out: dict, targets) -> str:
    """给模型的**事实本体**：与 `AJ_FACTS.materials[i]` **同一份结构**（逐字段相同）。"""
    want = {key_of(p) for p in targets}
    picked = [m for m in out["facts"]["materials"] if entry_key(m) in want]
    if not picked:
        picked = [m for m in out["facts"]["materials"]]
    body = []
    for m in picked:
        body.append(f"[RESCAN-FACTS {m.get('name')}]")
        body.append(json.dumps(m, ensure_ascii=False, indent=1))
    return "\n".join(body)


# ── §5 分级器：`--grade "<用户原话>"`（2026-10-22 首落地）────────────────────────
#
# 为什么放在这里、而不是让模型自己判：§5.2 的硬要求 —— 判定信号必须**可计算**、
# **跑在调用方**，否则既无法校验、也无法提前告知耗时。模型只做一件事：把**用户原话**原样交给调用方。
# 复用既有的模型可调用工具（`aj_rescan.py`，路径已在 SKILL 铁律⑦里固定）⇒ **不新增第二个入口**。
#
# ⭐ 合流点：本命令同时给出
#    ① 分级（分级器决定**何时允许看图**：只有 T2 ⇒ `allow_read_image=yes`）
#    ② 该看的关键帧路径（感知层 V2 抽好的 `keyframes` ⇒ 决定**看什么图**）
#   ⇒ 「分级器 + 看图」是一个机制，不是两套。
def grade_history_path(facts_path: str) -> str:
    """调用方历史表：**跨会话共享**（`<DSH_HOME>/aj-grade-history.json`）——
    它就是"这类需求做过没"的记忆，按会话各存一份会让同款需求每次都被当成第一次。
    """
    if not facts_path:
        return ""
    return aj_env.history_path(facts_path)


def lock_scope(args, in_dir: str) -> "list[str]":
    """本次重扫的**锁作用域** = 命令行给的素材夹/文件（resolve 后）。

    ⭐ §23.102：⛔ **不新写第二套锁** —— 直接复用 `aj_probe.acquire_probe_lock` 的同一套
       （路径算法也在 `aj_probe.probe_lock_path` 里，一把锁一个 home）。调用方那条路径
       （`aj_rescan.py --in <素材夹>`）与探针（`aj_probe.py <素材夹>`）算出来**就是同一把锁**
       ⇒ 「启动期探针」与「素材夹监听重扫」不会再对同一批素材目录"先清后抽"、
       互相清掉对方刚写的帧（§23.101 真机现场）。
    `--in <夹>` 里已经包含的定位参数**不再重复计入**（⛔ 否则同一个夹会算出两把不同的锁）。
    """
    root = Path(in_dir).resolve() if in_dir else None
    scope = [str(root)] if root else []
    for a in args:
        p = Path(a).resolve()
        if root and (p == root or root in p.parents):
            continue
        scope.append(str(p))
    return scope


def format_materials_table(facts: dict) -> str:
    """`--materials`：把事实里的素材摊成**一行一个**（只读、只用事实字段、不写任何东西）。

    为什么有它（2026-10-31 真机，快闪那一轮）：模型想按画幅/亮度挑素材，却去
    `Get-Content aj-facts.json | ConvertFrom-Json` —— 正是 SKILL ⑧ 明令禁止的写法
    （PS 5.1 读无 BOM UTF-8 会解错、报错时把整份原文回显）⇒ 一轮里读了 3 次，还顺手读了执行器源码。
    这里给它一条**干净、便宜**的路：想看数字就跑这一条，⛔ 不要开 JSON 原文。
    """
    mats = [m for m in (facts.get("materials") or []) if isinstance(m, dict)]
    if not mats:
        return "[MATERIALS] 事实里没有素材（materials 为空）⇒ 先让调用方扫描素材夹"
    rows = []
    for m in mats:
        name = str(m.get("name") or "?")
        kind = str(m.get("kind") or "?")
        try:
            dur = float(m.get("duration_s"))
        except (TypeError, ValueError):
            try:
                dur = float(m.get("duration") or 0) / 1e6
            except (TypeError, ValueError):
                dur = 0.0
        try:
            w, h = int(m.get("width") or 0), int(m.get("height") or 0)
        except (TypeError, ValueError):
            w = h = 0
        vis = m.get("visual") or {}
        beats = m.get("beats") or {}
        # ⚠️ 字段位置实测（2026-10-31 真机事实）：`brightness`/`sharpness` 在**素材顶层**，
        #    `highlights`/`cuts_s` 在 `visual` 里 ⇒ 两处都看，别只认一边。
        bright = m.get("brightness", vis.get("brightness"))
        sharp = m.get("sharpness", vis.get("sharpness"))
        parts = [name, kind, f"{dur:.2f}s"]
        if w and h:
            parts.append(f"{w}x{h}")
        if bright is not None:
            parts.append(f"亮度{bright}")
        if sharp is not None:
            parts.append(f"清晰{sharp}")
        # ⚠️ 运动量是选镜头的核心数字（2026-11-27 真机：摘要缺它，模型连开 3 个探针去拿）。
        #    只有视频素材有 motion_per_s；音频没有该键 ⇒ 音频行不打这一列。
        if kind == "video":
            mps = m.get("motion_per_s")
            parts.append(f"运动{mps:.1f}/s" if isinstance(mps, (int, float)) else "运动-")
        if vis.get("highlights"):
            parts.append(f"高光{len(vis['highlights'])}")
        if vis.get("cuts_s"):
            parts.append(f"切点{len(vis['cuts_s'])}")
        if beats.get("onsets"):
            parts.append(f"节拍{len(beats['onsets'])}")
        if beats.get("silence_segments"):
            parts.append(f"静音{len(beats['silence_segments'])}")
        if m.get("no_audio"):
            parts.append("无音轨")
        if m.get("speech"):
            parts.append("有口播")
        rows.append(" | ".join(str(x) for x in parts))
    head = ("[MATERIALS] " + str(len(rows)) +
            " 个素材 —— name | kind | 时长 | 宽x高 | 亮度 | 清晰 | 运动/s（视频才显示）"
            " | 高光N/切点N/节拍N/静音N（有才显示）")
    tail = ("[MATERIALS] 精确字段在 `AJ_FACTS[\"materials\"]`（脚本里直接迭代，零 token）；"
            "⛔ 不要 `Get-Content aj-facts.json` 读原文，⛔ 不要读执行器源码")
    return "\n".join([head] + [f"- {r}" for r in rows] + [tail])


def main(argv: "list[str]") -> int:
    aj_env.fix_stdio_encoding()
    args, flags, opts = [], set(), {}
    i = 1
    while i < len(argv):
        a = argv[i]
        if a in ("--facts", "--agents", "--in", "--max-new", "--deps", "--deps-reason", "--grade",
                 "--max-speech-s", "--speech-wall-s", "--revise-spec", "--ops", "--out"):
            opts[a] = argv[i + 1] if i + 1 < len(argv) else ""
            i += 2
            continue
        if a.startswith("--"):
            flags.add(a)
        else:
            args.append(a)
        i += 1
    facts_path = opts.get("--facts") or facts_path_from_env()
    # 会话分析目录：事实缺了就先用共享事实播种（只认同一个素材夹；⛔ 不写错素材）
    _seeded = aj_env.seed_session_facts(facts_path)
    if _seeded:
        print(f"[FACTS] seeded-from-shared {_seeded}")

    # ── Stage 3 最小修订：keep/cut/retime/restyle/reorder/retext/relayer（只动点名的镜头，不整片重写）────
    if opts.get("--revise-spec"):
        spec_path = Path(opts["--revise-spec"])
        ops_path = opts.get("--ops") or ""
        if not ops_path:
            print("[REVISE] FAIL 需要 --ops <ops.json>（{\"ops\":[...]}）")
            return 2
        try:
            spec = json.loads(spec_path.read_text(encoding="utf-8-sig"))
            doc = json.loads(Path(ops_path).read_text(encoding="utf-8-sig"))
            revised, notes = aj_checks.apply_revision_ops(spec, doc)
        except Exception as exc:                                # noqa: BLE001
            print(f"[REVISE] FAIL {type(exc).__name__}: {exc}")
            return 2
        out_path = Path(opts.get("--out") or spec_path)
        for note in notes:
            print(f"[REVISE] {note}")
        if "--no-write" not in flags:
            aj_probe.atomic_write_text(
                out_path, json.dumps(revised, ensure_ascii=False, indent=1), bom=True)
            print(f"[REVISE] OK -> {out_path}（{len(notes)} 条操作）")
        else:
            print(f"[REVISE] dry OK（{len(notes)} 条操作；未写文件）")
            print(json.dumps(revised, ensure_ascii=False, indent=1))
        return 0

    # ── ⭐ 2026-10-31 `--materials`：素材摊平表（**只读**；替代"用 PowerShell 读 aj-facts.json"）──
    if "--materials" in flags:
        if not facts_path:
            print("[ERROR] --materials 需要事实：给 `--facts X.json` 或先让调用方注入 $env:AJ_FACTS")
            return 2
        try:
            _facts = json.loads(Path(facts_path).read_text(encoding="utf-8-sig"))
        except Exception as exc:                                   # noqa: BLE001
            print(f"[ERROR] 读不了事实 {facts_path}：{type(exc).__name__}: {exc}")
            return 2
        print(format_materials_table(_facts))
        return 0

    # ── ⭐ §23.152 `--speech`：语音识别（**需许可**；不补扫、不动其它字段）──────────────────
    #  ⛔ 为什么许可检查在**这里**而不是靠提示词：上传音频是隐私边界，"模型很乖"不是判据 ✓。
    #  ⛔ 拿不到锁 ⇒ **跳过**（linked：等锁会把墙钟拖过 900 s 被别的进程抢锁重扫）。
    if "--speech" in flags:
        if not facts_path:
            print("[ERROR] --speech 需要事实：给 `--facts X.json` 或设 $env:AJ_FACTS")
            return 2
        # 本开源版不自带识别服务：没配 AJ_ASR_URL ⇒ 一次请求都不发，直接说清楚。
        if not (getattr(aj_probe, "ASR_URL", "") or "").strip():
            print("[SPEECH] skipped=no-endpoint 未配置 AJ_ASR_URL（本开源版不自带识别服务）"
                  "⇒ 本轮不做语音识别；配置一个兼容 OpenAI /v1/audio/transcriptions 的地址后重试")
            return 0
        allowed, why_perm = asr_permission(facts_path)
        if not allowed and "--allow-speech" not in flags:
            print(f"[SPEECH] skipped=no-permission（{why_perm}）：⛔ 一次上传都不发；"
                  f"用户在设置里开启语音上传后重试（或本次显式加 --allow-speech）")
            return 0
        lock, why_lock = aj_probe.acquire_probe_lock(
            lock_scope(args, opts.get("--in", "")), facts_path)
        if lock is None:
            print(f"[SPEECH] skipped=probe-lock 本轮语音跳过：同一个素材夹有探针/重扫在跑"
                  f"（{why_lock}）⇒ 下一轮补（⛔ 等锁会把墙钟拖过 900s 被抢锁）")
            return 0
        try:
            out = run_speech(facts_path=facts_path, agents_path=opts.get("--agents", ""),
                             budget_s=float(opts.get("--max-speech-s") or 0),
                             max_wall_s=float(opts.get("--speech-wall-s")
                                              or aj_probe.ASR_WALL_S),
                             force="--force-speech" in flags,
                             write="--no-write" not in flags)
            print(format_speech_report(out))
            return 0
        finally:
            aj_probe.release_probe_lock(lock)

    # ── `--grade "<用户原话>"`：只判定 + **冻结**（不补扫、不改事实 —— 改事实是 `--in/--all` 的事）──
    if opts.get("--grade"):
        if not facts_path:
            print("[ERROR] --grade 需要事实：给 `--facts X.json` 或先让调用方注入 $env:AJ_FACTS")
            return 2
        try:
            facts = json.loads(Path(facts_path).read_text(encoding="utf-8-sig"))
        except Exception as exc:                                   # noqa: BLE001
            print(f"[ERROR] 读不到事实 {facts_path}：{type(exc).__name__}: {exc}")
            return 2
        text = opts["--grade"]
        hist_path = grade_history_path(facts_path)
        freeze_path = aj_checks.grade_freeze_path(facts_path)
        old = aj_checks.load_freeze(freeze_path)
        grade = aj_checks.resolve_grade(
            facts.get("materials") or [], text,
            history=aj_checks.load_history(hist_path), role="query")
        # A/B 取证：历史被开关关掉时必须**说出来**（否则日志里只会看到 seen=False，无从判断原因）
        if not aj_checks.grade_history_enabled(hist_path):
            print("[INPUT] history=off（AJ_GRADE_HISTORY=0 或 aj-config.grade_history=off）⇒ seen 恒为 false，不读也不写（A/B 用）")
        _sample_frames = aj_checks.sample_opening_frames(facts)
        for line in aj_checks.input_report(grade, text, facts.get("materials") or [],
                                           _sample_frames):
            print(line)
        print(f"[INPUT] 事实：{facts.get('count')} 个素材 / {facts.get('total_seconds')}s"
              f"（来自 {facts_path}）")
        # ⭐ §5.4 运行内**冻结**（2026-10-22 修正，档案 §23.100）：把这一份结论冻下来，
        # 执行器整轮都用它 ⇒ 同一运行不会出现「告知一个档、读图许可是另一个档」。
        # ⛔ 这一支**不再写历史**（实测教训：它一写，同一运行的后半段就命中自己刚写的那条 ⇒
        #    seen=True ⇒ T2 降一级 ⇒ 许可与告知自相矛盾）；历史只由执行器在跑完时记一次。
        same_sig = bool(old.get("signature")) and old.get("signature") == grade.get("signature")
        # ⭐ §23.119：把**这一轮发给模型的关键帧清单**一起冻进去（`granted` ≤8）⇒ 事后能稽核
        #    "有没有读清单外的帧"（`scripts/audit-read-image.mjs` ✓）。
        # ⭐ 2026-11-07（P2 规划层重构）：这里**不再写 `aj-plan.json`、不再打 `[PLAN]`** ——
        #    填空式规划通道停用（能力实现保留在 `aj_checks`，P3 统一退役）。
        #    仍然保留：冻结（权威原话/轮次指纹/读图清单）＋ **资源分叉**一行（BGM 缺失/默认）。
        for _q in aj_checks.plan_questions(text, facts):
            if str(_q.get("q") or "").startswith("BGM"):
                print("[AJ] resource kind={} detail={} default={}".format(
                    _q.get("kind"), _q.get("q"), _q.get("default")))
        if aj_checks.save_freeze(freeze_path, grade, text,
                                 recorded=bool(old.get("recorded")) if same_sig else False,
                                 materials=facts.get("materials") or [],
                                 sample_frames=_sample_frames,
                                 # ⭐ §23.142（二轮核查 P0-1）：**这一刻 `text` 就是用户原话** ✓
                                 #    （模型原样传的 `--grade "…"` ✓）⇒ 落进冻结档当**权威原话** ✓，
                                 #    执行期拿它算轮次指纹 ✓ —— 脚本里的 `AJ_REQUEST` 是复述 ✗ 会忘更新 ✗。
                                 request_host=text):
            print(f"[INPUT] 本运行已冻结（{freeze_path}）：轮次指纹 + 读图清单已落盘 "
                  f"⇒ 执行器整轮都用这一份（⛔ 运行内不会再变）")
        # ── ⭐ §23.153 触发器 B：判完就**异步**开跑语音（⛔ 不拖慢 `--grade`，它每步都在等）──
        #  ⭐ 为什么放在**这里**而不是启动期感知：这一刻才有「许可 + 用户原话 + 档位」三件东西；
        #     启动期（`aj_probe.py`）通常还没有工作区，上传就是无许可上传（§23.151 ③）。
        _blocked, _why = speech_trigger_block(facts_path, facts, grade, flags)
        if not (getattr(aj_probe, "ASR_URL", "") or "").strip():
            print("[SPEECH] trigger=skip reason=no-endpoint（未配置 AJ_ASR_URL，本轮不做语音识别）")
        elif _blocked:
            print(f"[SPEECH] trigger=skip reason={_why}")
        else:
            _pend = len(speech_pending(facts, facts_path))
            _where = spawn_speech_detached(facts_path)
            if _where.startswith("spawn-failed"):
                print(f"[SPEECH] trigger=error {_where}（本轮按画面剪，⛔ 不挡出片）")
            else:
                print(f"[SPEECH] trigger=detached pending={_pend} 条"
                      f"（后台识别，不挡本轮；跑完事实里就有 speech，日志见 "
                      f"{Path(_where).name}）")
        return 0

    in_dir = opts.get("--in", "")
    # ⭐ §23.204：唯一的位置参数是**目录** ⇒ 等同 `--in`（SKILL ⑦ 教的就是 `aj_rescan.py <素材夹>`）。
    #    这样"切到另一个素材夹"无论写 `--in X` 还是位置参数 `X`，语义一致（切换 + materials_dir）。
    if not in_dir and len(args) == 1 and Path(args[0]).is_dir():
        in_dir = args[0]
    try:
        max_new = int(opts.get("--max-new") or 0)
    except ValueError:
        print(f"[ERROR] --max-new 不是整数：{opts.get('--max-new')}")
        return 2
    if not args and "--all" not in flags and not in_dir:
        print("用法：python aj_rescan.py <素材路径…> [--in <素材夹>] [--all] "
              "[--facts X.json] [--agents X.md] [--max-new N] [--deps ok] [--json] [--no-write]\n"
              "      python aj_rescan.py --grade \"<用户原话>\" [--facts X.json]"
              "   ← §5 分级：最终档 + 读图许可 + 该看的关键帧（只冻结，不改事实）\n"
              "      python aj_rescan.py --materials [--facts X.json]"
              "   ← 素材摊平表（宽高/亮度/清晰度/高光/切点/节拍/静音；⛔ 别去读 aj-facts.json 原文）\n"
              "      python aj_rescan.py --revise-spec aj-spec.json --ops ops.json [--out X.json]"
              "   ← Stage 3 最小修订 keep/cut/retime/restyle/reorder/retext/relayer（默认原地写）")
        return 2
    if not facts_path and not args and not in_dir:
        print("[ERROR] 既没有素材路径，也没有 --facts/$env:AJ_FACTS ⇒ 不知道该补扫什么")
        return 2

    # ⭐ §23.102：与 `aj_probe.py` **同一把锁** —— 同一个素材夹同一时刻只允许一个"抽帧的人"。
    # 代价（用户已裁决、接受）：那一轮**监听重扫可能被跳过** —— 比"两个一起抽 ⇒ 互相清帧"划算。
    # ⛔ 被跳过时**必须留下可见痕迹**（下面两行 `[RESCAN]` 会进调用方的 `aj-perception.log`），
    #    并带 `skipped=probe-lock` 标记：调用方据此 requestRescan ⇒ **下一轮真的补上**（不是静默丢）。
    lock, why = aj_probe.acquire_probe_lock(lock_scope(args, in_dir), facts_path)
    if lock is None:
        print(f"[RESCAN] skipped=probe-lock 本轮重扫被跳过：同一个素材夹已有探针/重扫在跑（{why}）"
              f"⇒ 下一轮补（⛔ 两个一起抽会互相清掉对方刚写的帧）")
        print("[RESCAN] 说明：本轮**一条素材都没扫、也没改事实**；"
              "下一轮变更/监听会补上，也可以等它跑完再调一次 aj_rescan")
        return 0
    try:
        out = run(args, facts_path=facts_path, agents_path=opts.get("--agents", ""), in_dir=in_dir,
                  max_new=max_new, all_="--all" in flags, deps=opts.get("--deps", "ok"),
                  deps_reason=opts.get("--deps-reason", ""), write="--no-write" not in flags)
        print(format_report(out, out["targets"]))
        print(facts_block(out, out["targets"]))
        if "--json" in flags:
            print("[RESCAN-JSON]")
            print(json.dumps(out["facts"], ensure_ascii=False, indent=1))
        if not out["targets"]:
            # 目标空（例如素材夹还不存在）⇒ 不是错误，如实说一句
            print("[RESCAN] 没有可补扫的素材（目标为空）")
            return 0
        return 0
    finally:
        aj_probe.release_probe_lock(lock)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
