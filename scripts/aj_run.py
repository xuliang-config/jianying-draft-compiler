#!/usr/bin/env python3
"""AJ 剪辑脚本执行器（C2 钩子式）。

设计要点：
  · **原样执行**模型写的完整脚本 —— 模型脚本**不需要知道本 runner 存在**
  · 用猴子补丁包装 `DraftFolder.create_draft` **捕获草稿对象**
  · 执行后统一校验 → **模型抄没抄 assert 都会被查**
  · 契约零变化 → **已有模板全部继续可用**（这是选 C2 而非 C1 的理由）

用法：`python aj_run.py <剪辑脚本.py>`

退出码：0 全部通过 / 1 校验失败（草稿保留）/ 2 runner 自身错误
"""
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

sys.dont_write_bytecode = True       # ⛔ 必须在导入同目录模块**之前**设：否则会在 build/aj-lib 里
#                                      生成 __pycache__，被打包门禁拒绝。以前只靠外部环境变量
#                                      PYTHONDONTWRITEBYTECODE=1 兜着，漏一次就漏（已经漏过三次）。
import json
import re
import atexit
import hashlib
import os
import runpy
import shutil
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aj_checks  # noqa: E402
import aj_env     # noqa: E402
import aj_report  # noqa: E402

# 本轮**自动补登记**的 speed 悬空引用条数（`_patch_register_speed_refs` 用）。
# ⚠️ 2026-11-01 真机：「识字幕剪口播」那轮 35 条字幕 ⇒ 同一条 ~500 字的 warn 被打了 **24 次**
#    （≈12 KB，几乎全是重复）⇒ 模型上下文被无谓撑大。长文只打第一次，多出来的在轮末补一行计数。
_SPEED_REF_FIXED = 0


# ── ⭐ 2026-11-07（P2 规划层重构）：方案/spec 门 ─────────────────────────────
# 新流程：模型先写 `aj-proposal.md` + `aj-spec.json`，再写脚本；脚本只读注入的 `AJ_SPEC`。
# 这里只做**运行前**判定：spec 的技术错误与用户明确要求（rc=2）；审美/方案自洽交给 S5 只 warn。
# ⛔ 旧规划声明通道（`aj-plan.json` / `AJ_PLAN_*`）已于 P3 退役：不再注入、不再回收、不再写盘。

def _host_request(facts_path: str) -> str:
    """本轮**权威原话**（冻结档 → `aj-intent.json` 回退）；拿不到 ⇒ ""。"""
    return resolve_host_request(facts_path)


_CONFIRM_ONLY_RE = re.compile(
    r"^(?:确认|确定|好的|好|可以|行|继续|没问题|同意|ok|yes)[。.!！~～\s]*$", re.IGNORECASE)


def _is_confirm_only(text: str) -> bool:
    return bool(text) and bool(_CONFIRM_ONLY_RE.match(str(text).strip()))


def resolve_host_request(facts_path: str) -> str:
    """统一权威原话：冻结档 `request_host` 与调用方意图监听 `aj-intent.json` 二选一。

    轮次对齐（⛔ 不用 `intent.hash` 比 `signature`，两者语义不同）：
      · 两边 `request_round_id` 相同 ⇒ 同一轮，用冻结档；
      · 冻结档比最后一条人话更新（`frozen_ms >= intent.at`）⇒ 用冻结档；
      · 否则新的人话优先；纯确认（确认/继续/好的…）不算新需求。
    纯确认若两边都是，返回 ""（保持“缺省不判”的现有行为）。
    """
    try:
        freeze = aj_checks.load_freeze(aj_checks.grade_freeze_path(facts_path)) or {}
        f_host = str(freeze.get("request_host") or "").strip()
        intent = aj_checks.intent_request(facts_path) or {}
        i_text = str(intent.get("text") or "").strip()
        # 旧冻结档曾把权威原话截到 120 字符；调用方意图若是它的完整延长版，用完整那句，
        # 否则点名素材/时长会漏掉截断点之后的部分（2026-11-19 真机：第 4 个素材被漏）。
        if f_host and i_text and len(i_text) > len(f_host) and i_text.startswith(f_host):
            f_host = i_text
        if not i_text:
            # 没有调用方意图时，纯确认不能当需求（否则时长/binding 全丢）。
            return "" if _is_confirm_only(f_host) else f_host
        if not f_host:
            return "" if _is_confirm_only(i_text) else i_text
        if _is_confirm_only(i_text) and _is_confirm_only(f_host):
            # 两边都只是确认：本轮没有可解析的需求，保持“缺省不判”。
            return ""
        if aj_checks.request_round_id(f_host) == aj_checks.request_round_id(i_text):
            # 同一轮以冻结档为准，但确认不能压过同轮的真实需求。
            return i_text if _is_confirm_only(f_host) else f_host
        i_at = intent.get("at")
        f_ms = freeze.get("frozen_ms")
        if isinstance(i_at, (int, float)) and isinstance(f_ms, (int, float)) and f_ms >= i_at:
            # 冻结档更新，但它若只是之后的一句“确认”，保留此前的真实需求。
            if _is_confirm_only(f_host):
                return "" if _is_confirm_only(i_text) else i_text
            return f_host
        if _is_confirm_only(i_text):
            return "" if _is_confirm_only(f_host) else f_host
        return i_text
    except Exception:                                       # noqa: BLE001
        return ""


def _print_resource_lines(facts_path: str) -> None:
    """把本轮**点名 BGM 缺失/默认处置**打到 stdout（模型可见）。

    2026-11-07 真机：调用方的自动 `--grade` 只在 `aj-perception.log` 里留一行，模型看不到；
    `aj_run` 每个脚本都会跑，所以在这里补一次（与 `aj_rescan --grade` 同一 `plan_questions`）。
    """
    if not facts_path:
        return
    facts = _facts_json(facts_path)
    req = _host_request(facts_path)
    if not req or not isinstance(facts, dict):
        return
    try:
        for q in aj_checks.plan_questions(req, facts):
            if str(q.get("q") or "").startswith("BGM"):
                print("[AJ] resource kind={} detail={} default={}".format(
                    q.get("kind"), q.get("q"), q.get("default")))
    except Exception:                                       # noqa: BLE001
        return


def _spec_work_mode_detail(facts_path: str) -> "tuple[str, str]":
    """工作模式与**取值来源**（`source` ∈ env / file / none）—— 后者只为取证，不参与判定。

    优先级：**显式环境变量** `AJ_WORK_MODE` > `aj-config.json`（**会话目录优先，回落到
    harness 根**）> 旧传输键 `work_mode`（调用方早期把配置注入成 env 时的产物）> 缺省 `default`。

    ⭐ 2026-11-12 真机：界面「方案确认」开关写回 aj-config.json 后不生效 —— 根因是调用方把
    `work_mode` 注入进了 `process.env`，harness 继承后执行器 env 优先，启动时的旧值把新值压住。
    调用方已不再注入；这里再把**文件**排在旧键之前，任何遗留/误注入的 `work_mode` 都不能再
    盖掉界面的选择。`AJ_WORK_MODE` 是显式覆盖通道，语义保持不变（仍压过文件）。
    """
    raw = (os.environ.get("AJ_WORK_MODE") or "").strip().lower()
    if raw in ("custom", "default"):
        return raw, "env"
    if facts_path:
        cfg_path = aj_env.config_path(facts_path)
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig")) if cfg_path.is_file() else {}
        except Exception:                                   # noqa: BLE001
            cfg = {}
        mode = str((cfg or {}).get("work_mode") or "").strip().lower()
        if mode in ("custom", "default"):
            return ("custom" if mode == "custom" else "default"), "file"
    raw = (os.environ.get("work_mode") or "").strip().lower()
    if raw in ("custom", "default"):
        return raw, "env"
    return "default", "none"


def _spec_work_mode(facts_path: str) -> str:
    """只取模式（判定用）。"""
    return _spec_work_mode_detail(facts_path)[0]


# ── custom 门：等待确认的时刻戳 ─────────────────────────────────────────────
# ⭐ 2026-11-12 真机：模型自己把 review_state 填成 approved，并拿**被拦之前**的用户消息
#    蒙混过关（用户根本没看到方案）⇒ 确认下限必须抬到「执行器最近一次要求确认」之后。
_REVIEW_ASK_NAME = "aj-review-ask.json"
_RUN_LOCK_STALE_S = 900.0       # 运行锁超时（持锁进程已死也当残留清理）


def _run_lock_path(facts_path: str, folder: str):
    """同一个素材夹的运行锁（与事实同级）。键 = 素材夹绝对路径 —— ⛔ 不是素材列表。"""
    if not facts_path or not folder:
        return None
    try:
        key = os.path.normcase(os.path.realpath(str(folder)))
    except OSError:
        key = os.path.normcase(str(folder))
    digest = hashlib.sha1(key.rstrip("\\/").encode("utf-8")).hexdigest()[:12]
    return Path(facts_path).with_name("aj-run-%s.lock" % digest)


def _release_run_lock(lock) -> None:
    if lock is None:
        return
    try:
        import aj_probe
        aj_probe._lock_rm(lock)
    except Exception:                                       # noqa: BLE001
        try:
            lock.unlink()
        except OSError:
            pass


def _acquire_run_lock(facts_path: str, folder: str) -> "tuple[object, str]":
    """同一素材夹同时只允许一个 `aj_run`；返回 `(锁路径|None, 拿不到的原因)`。

    ⭐ 2026-11-12 并发：冻结档 / 运行计数 / 防抖状态 / `aj-last-film` 都是**全应用一份**，
    同一夹两次运行会互相覆盖；草稿同名还会 `allow_replace` 互删。跨夹共享见
    `facts_workspace_verdict`（那道是"事实属于谁"的自证）。
    """
    lock = _run_lock_path(facts_path, folder)
    if lock is None:
        return None, ""
    # 重入：本进程树里已有一次运行持有这把锁（回归外壳脚本内部再调 `aj_run` 就是这种），
    # 直接放行且不注册释放 —— 释放归最外层持有者。⛔ 靠 env 传递，⛔ 不认 pid 猜测。
    if os.environ.get("AJ_RUN_LOCK") == str(lock):
        return lock, ""
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        import aj_probe
    except Exception:                                       # noqa: BLE001
        return None, ""                                     # 锁机制不可用 ⇒ ⛔ 不挡主流程
    for attempt in (0, 1):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                other = lock.read_text(encoding="utf-8", errors="replace").strip().splitlines()[0]
            except (OSError, IndexError):
                other = ""
            try:
                age = time.time() - lock.stat().st_mtime
            except OSError:
                age = 0.0
            alive = aj_probe._pid_alive(int(other)) if other.isdigit() else False
            if attempt == 0 and (not alive or age > _RUN_LOCK_STALE_S):
                if aj_probe._lock_rm(lock):
                    continue
            return None, "pid=%s 已持有 %s 的运行锁（%.0fs）" % (other or "?", Path(folder).name, age)
        except OSError:
            return None, ""
        try:
            os.write(fd, str(os.getpid()).encode("ascii"))
        finally:
            os.close(fd)
        os.environ["AJ_RUN_LOCK"] = str(lock)
        atexit.register(_release_run_lock, lock)
        return lock, ""
    return None, ""


def _workspace_guard(facts_path: str) -> bool:
    """运行前自证「事实属于当前工作区」。True=继续；False=已打 FAIL。"""
    if not facts_path:
        return True
    facts = _facts_json(facts_path)
    verdict, detail = aj_checks.facts_workspace_verdict(facts, os.getcwd(), facts_path)
    if verdict == "mismatch":
        aj_report.line("warn", value=f"facts-workspace-mismatch {detail}")
        aj_report.fail("facts-workspace-mismatch")
        return False
    if verdict == "unknown" and detail:
        aj_report.line("warn", value=f"facts-workspace-unknown {detail}")
    return True



def _review_ask_path(facts_path: str):
    return Path(facts_path).with_name(_REVIEW_ASK_NAME) if facts_path else None


def _write_review_ask(facts_path: str, reason: str) -> float:
    """记下"此刻开始等用户确认"，返回 epoch 秒；写不了就返回 0（不阻断判定）。"""
    p = _review_ask_path(facts_path)
    if p is None:
        return 0.0
    now = time.time()
    try:
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps({"at": now, "reason": reason}, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, p)                                  # 原子替换：并发读不会看到半截 JSON
    except Exception:                                       # noqa: BLE001
        return 0.0
    return now


def _read_review_ask(facts_path: str) -> float:
    p = _review_ask_path(facts_path)
    if p is None or not p.is_file():
        return 0.0
    try:
        rec = json.loads(p.read_text(encoding="utf-8-sig"))
        return float(rec.get("at") or 0.0)
    except Exception:                                       # noqa: BLE001
        return 0.0


def _clear_review_ask(facts_path: str) -> None:
    p = _review_ask_path(facts_path)
    try:
        if p is not None and p.is_file():
            p.unlink()
    except OSError:
        pass


def _spec_gate(spec, spec_err: str, facts_path: str) -> bool:
    """运行脚本前的门。True=放行；False=已打 FAIL，调用方直接 rc=2。

    · spec 存在 ⇒ `[AJ] spec` 行 + 技术/要求类问题**只发 warn**（2026-11-20 用户裁决：
      spec 是规划产物，检查层不做内容合规；脚本真跑不通会在运行期暴露）。
    · custom 模式 ⇒ `review_state=approved` **且**调用方登记的最后一条用户消息晚于方案（见下）——
      这是工作流门，不是内容检查，仍然拦。
    · 没有 spec ⇒ default 只 warn 继续；custom 直接 FAIL。

    ⭐ 2026-11-07 真机（T5 第二次失败）：模型自己往 spec 里写 `review_state="approved"`，
    custom 门形同虚设 ⇒ 确认改为**调用方时钟**判据：`aj-intent.json.at` 必须晚于 proposal/spec
    的出现时间。模型能改 spec 的任何字段，改不了调用方按会话日志写的时间戳。
    """
    mode = _spec_work_mode(facts_path)
    _expect = aj_checks.spec_path(facts_path) or "aj-spec.json（与 aj-facts.json 同目录，或当前目录）"
    if spec is None and spec_err:
        if mode == "custom":
            aj_report.line("warn", value=f"spec-unreadable {spec_err}")
            aj_report.fail("spec-unreadable")
            return False
        aj_report.line("warn", value=f"spec-unreadable {spec_err}（default 模式按无 spec 继续）")
        return True
    if not isinstance(spec, dict):
        if mode == "custom":
            aj_report.line("warn", value=(
                "spec-missing-custom=custom 模式要求先写 aj-proposal.md + aj-spec.json"
                f"（期望位置：{_expect}），经用户确认后在 spec 里写 review_state=\"approved\" 再跑脚本"))
            aj_report.fail("spec-missing")
            return False
        aj_report.line("warn", value=(
            "spec-missing=本轮没有 aj-spec.json（default 模式按旧路径继续）→ 建议先写 "
            "aj-proposal.md（四节）再写 aj-spec.json（schema 见 references/spec-template.md）；"
            f"期望位置：{_expect}"))
        return True

    fields = aj_checks.spec_report_fields(spec)
    aj_report.line("spec", value=(
        f"shots={fields['shots']} duration={fields['duration']} canvas={fields['canvas']} "
        f"bgm={fields['bgm']} unknowns={fields['unknowns']}"))

    if not _BUILD:                                  # 主路径只留 spec 行 + custom 门；内容类预检已停用
        facts = _facts_json(facts_path)
        request = _host_request(facts_path)
        sample = facts.get("sample")
        try:
            problems = aj_checks.spec_preflight(spec, facts, request=request)
        except Exception as exc:                                # noqa: BLE001
            problems = [f"spec_preflight 自身崩溃：{type(exc).__name__}: {exc}"]
        try:
            for msg in aj_checks.spec_request_miss(spec, request, facts.get("materials") or [],
                                                   sample=sample):
                if msg not in problems:
                    problems.append(msg)
        except Exception as exc:                                # noqa: BLE001
            problems.append(f"spec_request_miss 自身崩溃：{type(exc).__name__}: {exc}")
        if isinstance(sample, dict):
            try:
                for msg in aj_checks.spec_evidence_check(spec, facts, sample=sample):
                    if msg not in problems:
                        problems.append(msg)
            except Exception as exc:                            # noqa: BLE001
                problems.append(f"spec_evidence_check 自身崩溃：{type(exc).__name__}: {exc}")
        # ⭐ 2026-11-20 用户裁决：spec 是**规划产物**，技术/要求类问题只提示，不拦脚本 ——
        #    真正的语法错误会在脚本运行时自己暴露；能拦的只剩 custom 模式的工作流门（缺 spec / 未确认）。
        if problems:
            for msg in problems:
                aj_report.line("warn", value=f"spec-preflight {msg}（提示，不判失败）")
            aj_report.line("warn", value=(
                f"spec-preflight-count={len(problems)}（提示，不判失败；脚本照跑，"
                "运行期若真的跑不通会由脚本异常/结构检查报出来）"))
        else:
            aj_report.check("spec_preflight", True, "")
        try:
            _cap = aj_checks.spec_sample_capacity_note(spec, facts)
        except Exception:                                       # noqa: BLE001
            _cap = ""
        if _cap:
            aj_report.line("warn", value=_cap)

    if mode == "custom":
        state = str(spec.get("review_state") or "").strip().lower()
        if state != "approved":
            _write_review_ask(facts_path, "pending")
            aj_report.line("warn", value=(
                f"spec-review-pending=custom 模式：spec 的 review_state={state or '缺失'}"
                f"（需要 approved）→ 先把 aj-proposal.md / aj-spec.json 给用户确认，"
                f"**等用户回话**后在 spec 里写 review_state=\"approved\" 再重跑"
                f"（⛔ 模型不许自己填 approved）"))
            aj_report.fail("spec-review-pending")
            return False
        # ⭐ 用户确认的**唯一证据**是调用方时钟：`aj-intent.json.at` 晚于方案出现时间。
        _plan = ""
        _spec_file = aj_checks.spec_path(facts_path)
        if _spec_file:
            _prop = Path(_spec_file).with_name(aj_checks.PROPOSAL_NAME)
            _plan = str(_prop if _prop.is_file() else Path(_spec_file))
        _ask_at = _read_review_ask(facts_path)
        _seen, _why = aj_checks.user_confirm_after_plan(facts_path, _plan, not_before=_ask_at)
        if not _seen:
            # ⭐ 抬高下限：被拦之后必须**再**收到一条用户消息（不能拿被拦之前的闲聊当授权）
            _write_review_ask(facts_path, "no-user-after-plan")
            aj_report.line("warn", value=(
                f"spec-review-pending=custom 模式：spec 写了 review_state=approved，但{_why}。"
                "⇒ 现在**停下**，把方案摘要直接发给用户（⛔ 只写文件不算给用户看），"
                "等用户下一条回话再跑；⛔ 模型不得自己填 approved、⛔ 不得把旧消息当确认"))
            aj_report.fail("spec-review-pending")
            return False
        _clear_review_ask(facts_path)
        aj_report.line("review", value=f"user-confirmed {_why}")
    return True


def _spec_warn(draft_json: Path, spec) -> None:
    """S5：spec ↔ 成片**只报可计算项**（建议型，⛔ 不改 rc）。"""
    if not isinstance(spec, dict):
        return
    try:
        content = json.loads(Path(draft_json).read_text(encoding="utf-8-sig"))
        notes = aj_checks.spec_draft_consistency(content, spec)
    except Exception as exc:                                # noqa: BLE001
        aj_report.line("warn", value=f"spec-consistency-skipped={type(exc).__name__}: {exc}")
        return
    for note in notes:
        aj_report.line("warn", value=f"spec-drift {note}")


def _add_spec_layers(draft, spec, facts) -> int:
    """把 spec.layers 的 pip/split 统一落成叠加轨片段（模板可调用）。

    调用时机：**主轨镜头全部 add_segment 之后**再调用，叠加轨才会在主轨上层。
    ⛔ 只驱动 pip/split；text/callout 仍由 `text[]`/文字轨承载。
    ⛔ 不改主轨、不改 spec；缺素材/越界/同轨重叠只跳过并 `[AJ] warn layers ...`。
    """
    if not isinstance(spec, dict):
        return 0
    placements, notes = aj_checks.spec_layer_placements(spec, facts)
    for note in notes:
        aj_report.line("warn", value=f"layers {note}")
    if not placements:
        return 0
    from pyJianYingDraft import (                              # noqa: PLC0415
        ClipSettings, CropSettings, KeyframeProperty, TrackSpec, TrackType, VideoMaterial,
        VideoSegment, trange)
    # 图层的扩展能力（抠像/混合/裁切）不在 placement 里，按 shot_id + layer_index 回查 spec
    layer_lookup: dict = {}
    for i, shot in enumerate(spec.get("shots") or []):
        if not isinstance(shot, dict):
            continue
        layers = shot.get("layers")
        if not isinstance(layers, list):
            continue
        layer_lookup[str(shot.get("id") if shot.get("id") is not None else i + 1)] = layers
    added = 0
    for p in placements:
        track = p["track"]
        if track == "主轨道":
            aj_report.line("warn", value=f"layers {p['shot_id']}.layers[{p['layer_index']}]"
                                         f" 的 track=主轨道 ⇒ 跳过（pip/split 必须用叠加轨）")
            continue
        try:
            if track not in draft.tracks:
                draft.append_track(TrackSpec(TrackType.video, track))
            _layers = layer_lookup.get(str(p["shot_id"])) or []
            layer = _layers[p["layer_index"]] if p["layer_index"] < len(_layers) else {}
            layer = layer if isinstance(layer, dict) else {}
            lflip = p.get("flip") if isinstance(p.get("flip"), dict) else {}
            crop = layer.get("crop") if isinstance(layer.get("crop"), dict) else None
            if crop:
                lmaterial = VideoMaterial(p["path"], crop_settings=CropSettings(
                    **{k: _num(v, 0.0) for k, v in crop.items()}))
            else:
                lmaterial = VideoMaterial(p["path"])
            seg = VideoSegment(
                lmaterial,
                trange(int(round(p["target_start"] * 1e6)),
                       int(round(p["target_dur"] * 1e6))),
                source_timerange=trange(int(round(p["src_in"] * 1e6)),
                                        int(round((p["src_out"] - p["src_in"]) * 1e6))),
                clip_settings=ClipSettings(scale_x=p["scale"], scale_y=p["scale"],
                                           transform_x=p["position"][0],
                                           transform_y=p["position"][1],
                                           flip_horizontal=bool(lflip.get("h")),
                                           flip_vertical=bool(lflip.get("v"))),
                volume=0.0)
            _apply_visual_extras(seg, layer, draft)
            # 图层关键帧：t 相对**图层片段起点**（与主轨同口径），末点钳到片段尾前 1ms
            dur_us = int(round(p["target_dur"] * 1e6))
            lkfs = p.get("keyframes")
            if isinstance(lkfs, list) and lkfs:
                for prop_name in _KEYFRAME_PROPS:
                    pts = [kf for kf in lkfs if isinstance(kf, dict)
                           and str(kf.get("prop") or "").strip() == prop_name]
                    if not pts:
                        continue
                    member = getattr(KeyframeProperty, prop_name)
                    for kf in sorted(pts, key=lambda x: _num(x.get("t"), 0.0) or 0.0):
                        offset_us = min(int(round((_num(kf.get("t"), 0.0) or 0.0) * 1e6)),
                                        max(0, dur_us - 1000))
                        seg.add_keyframe(member, offset_us,
                                         float(_num(kf.get("value"), 0.0) or 0.0))
            draft.add_segment(seg, track)
            added += 1
        except Exception as exc:                              # noqa: BLE001
            aj_report.line("warn", value=f"layers {p['shot_id']}.layers[{p['layer_index']}]"
                                         f" 落轨失败：{type(exc).__name__}: {exc}")
    if added:
        aj_report.line("layers", value=f"spec.layers 落轨 {added}/{len(placements)} 层"
                                       f"（pip/split；文字/标注仍走文字轨）")
    return added


# ── ⭐ 2026-11-20 工作流重构：确定性 spec→草稿编译器 ─────────────────────────
# 用法：`python aj_run.py --build [--dry]`
# 模型只写 aj-spec.json，不再写 Python。本段按 spec 生成草稿；结构校验只保留六项：
# json / schema+枚举 / 素材引用 / 零长度 / 悬空引用 / 时间轴自洽，外加草稿落盘。
_BUILD = False
_BUILD_CHECKS = ("json", "schema", "materials", "zero_length", "dangling", "timeline")
_MAIN_TRACK = "主轨道"

# ⭐ 2026-11-22 P0 承载位：关键帧 / 转场时长 / 文字样式
# 关键帧白名单与值域（库 `KeyframeProperty`；⛔ 不含 uniform_scale —— 库在 uniform_scale=True 时
# 会把它改写成 scale_x，落盘后 on=true 与 scale_x 关键帧并存，剪映里多半不生效；缩放一律写
# scale_x + scale_y 成对，add_keyframe 会自动把 uniform_scale 关掉）。
_KEYFRAME_LIMITS = {
    "scale_x": (0.01, 10.0), "scale_y": (0.01, 10.0),
    "position_x": (-2.0, 2.0), "position_y": (-2.0, 2.0),
    "rotation": (-360.0, 360.0), "alpha": (0.0, 1.0), "volume": (0.0, 1.5),
    "brightness": (-1.0, 1.0), "contrast": (-1.0, 1.0), "saturation": (-1.0, 1.0),
}
_KEYFRAME_PROPS = ("alpha", "scale_x", "scale_y", "position_x", "position_y",
                   "rotation", "volume", "brightness", "contrast", "saturation")
_TEXT_STYLE_KEYS = ("size", "color", "bold", "italic", "underline", "align",
                    "alpha", "vertical", "letter_spacing", "line_spacing")


def _enum_get(family: str, name):
    """按真实枚举成员名取枚举；取不到时给同类里最接近的三个名字。"""
    import pyJianYingDraft as _P

    cls = {
        "filter": _P.FilterType, "effect": _P.VideoSceneEffectType,
        "character_effect": _P.VideoCharacterEffectType,
        "transition": _P.TransitionType, "intro": _P.IntroType,
        "outro": _P.OutroType, "group": _P.GroupAnimationType,
        "mask": _P.MaskType, "text_intro": _P.TextIntro,
        "text_outro": _P.TextOutro, "text_loop": _P.TextLoopAnim,
        "mix_mode": _P.MixModeType, "font": _P.FontType,
        "audio_scene": _P.AudioSceneEffectType, "tone": _P.ToneEffectType,
        "speech_to_song": _P.SpeechToSongType,
    }[family]
    raw = str(name or "").strip()
    if not raw:
        return None, ""
    member = getattr(cls, raw, None)
    if member is not None:
        return member, ""
    import difflib

    close = difflib.get_close_matches(raw, [m.name for m in cls], n=3, cutoff=0.35)
    hint = f"；最接近：{'、'.join(close)}" if close else ""
    return None, f"{raw}（不是合法的 {family} 名{hint}）"


def _effect_get(name):
    """特效横跨 Scene / Character 两族，两族都试。"""
    member, err = _enum_get("effect", name)
    if member is not None:
        return member, ""
    member2, _err2 = _enum_get("character_effect", name)
    if member2 is not None:
        return member2, ""
    return None, err


def _audio_effect_get(name):
    """音频音效横跨 场景音 / 音色 / 声音成曲 三族，三族都试（一类只能加一个）。"""
    last_err = ""
    for family in ("audio_scene", "tone", "speech_to_song"):
        member, err = _enum_get(family, name)
        if member is not None:
            return member, ""
        last_err = last_err or err
    return None, last_err


_BEAUTY_CATEGORY = {20: "auto-beauty", 21: "auto-beauty2", 22: "makeup",
                    23: "auto-beauty3", 24: "manual-figure"}


class _RawJsonMaterial:
    """自拼素材（美颜 `figure`）→ 伪装成库素材对象：导出时原样写回 `materials.effects`。"""

    def __init__(self, data: dict):
        self.data = data
        self.global_id = data["id"]

    def export_json(self):
        return self.data


def _rgba(color) -> str:
    """`#RRGGBB` / `#RRGGBBAA` → 库要求的 `#RRGGBBAA`（小写）。"""
    raw = str(color or "").strip().lstrip("#")
    if len(raw) == 6:
        raw += "FF"
    return "#" + raw.lower()


def _apply_visual_extras(seg, visual: dict, draft) -> None:
    """镜头画面的补充能力：抠像 / 混合模式 / 画布填充 / 美颜。⛔ 必须在 add_segment 之前调用。"""
    chroma = visual.get("chroma")
    if isinstance(chroma, dict) and chroma.get("color"):
        seg.add_chroma(
            _rgba(chroma.get("color")),
            intensity=_num(chroma.get("intensity"), 20.0) or 0.0,
            shadow=_num(chroma.get("shadow"), 0.0) or 0.0,
            edge_smooth=_num(chroma.get("edge_smooth"), 0.0) or 0.0,
            spill=_num(chroma.get("spill"), 0.0) or 0.0,
        )
    mix = visual.get("mix_mode")
    if mix:
        member, _e = _enum_get("mix_mode", mix)
        if member is not None:
            seg.set_mix_mode(member)
    bg = visual.get("background")
    if isinstance(bg, dict) and bg.get("type"):
        seg.add_background_filling(
            str(bg.get("type")).strip().lower(),
            blur=_num(bg.get("blur"), 0.0625) or 0.0,
            color=_rgba(bg.get("color") or "#00000000"),
        )
    beauty = visual.get("beauty")
    if isinstance(beauty, list):
        for item in beauty:
            if not isinstance(item, dict) or not str(item.get("effect_id") or "").strip():
                continue
            etype = int(_num(item.get("effect_type"), 20) or 20)
            key = str(item.get("intensity_key") or "intensity")
            # 实测（beauty-panel §1.2）：`intensity_key` 与 `adjust_params[].name` 可不同
            # —— 瘦脸的键是 face_adjust_TotalFace，参数名却是 intensity。
            pname = str(item.get("adjust_name") or "intensity")
            mem = {
                "id": uuid_hex(),
                "effect_id": str(item["effect_id"]).strip(),
                "resource_id": str(item["effect_id"]).strip(),
                "type": "figure",
                "category_id": str(item.get("category_id")
                                   or _BEAUTY_CATEGORY.get(etype, "")),
                "item_effect_type": etype,
                "value": 1.0,
                "apply_target_type": 0,
                "intensity_key": key,
                "adjust_params": [{"name": pname,
                                   "value": float(_num(item.get("intensity"), 50.0) or 0.0),
                                   "default_value": 0.0}],
                "formula_id": "",
                "face_adjust_params": [],
                "enable_skin_tone_correction": False,
                "algorithm_artifact_path": "",
            }
            # 素材登记在 `materials.filters`（导出到草稿 JSON 的 `materials.effects`），
            # 与 2026-10-21 真机验收的美颜草稿同一落点。
            draft.materials.filters.append(_RawJsonMaterial(mem))
            seg.extra_material_refs.append(mem["id"])


def uuid_hex() -> str:
    import uuid
    return uuid.uuid4().hex


def _visual_extras_problems(visual: dict, where: str) -> "list[tuple[str, str]]":
    """抠像 / 混合模式 / 画布填充 / 美颜：镜头 `visual` 与 `layers[j]` 共用一套校验。"""
    probs: "list[tuple[str, str]]" = []

    def bad(check: str, msg: str) -> None:
        probs.append((check, msg))

    crop = visual.get("crop")
    if crop is not None:
        cw = f"{where}.crop"
        crop_keys = ("upper_left_x", "upper_left_y", "upper_right_x", "upper_right_y",
                     "lower_left_x", "lower_left_y", "lower_right_x", "lower_right_y")
        if not isinstance(crop, dict):
            bad("schema", f"{cw} 应为对象（8 个归一化角点坐标）")
        else:
            unknown = [k for k in crop if k not in crop_keys]
            if unknown:
                bad("schema", f"{cw} 不认识的键 {unknown}（可用：{'/'.join(crop_keys)}）")
            missing = [k for k in crop_keys if k not in crop]
            if missing:
                bad("schema", f"{cw} 缺 {missing}（8 个归一化角点必须写全）")
            for k in crop:
                if k in crop_keys:
                    v = _num(crop.get(k))
                    if v is None or not 0 <= v <= 1:
                        bad("schema", f"{cw}.{k}={crop.get(k)!r}（0~1，左上原点）")
    chroma = visual.get("chroma")
    if chroma is not None:
        cw = f"{where}.chroma"
        if not isinstance(chroma, dict):
            bad("schema", f"{cw} 应为对象 {{color,intensity,shadow,edge_smooth,spill}}")
        else:
            color = str(chroma.get("color") or "").strip()
            if not re.fullmatch(r"#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?", color):
                bad("schema", f"{cw}.color={chroma.get('color')!r}（#RRGGBB 或 #RRGGBBAA）")
            for key in ("intensity", "shadow", "edge_smooth", "spill"):
                if chroma.get(key) is None:
                    continue
                v = _num(chroma.get(key))
                if v is None or not 0 <= v <= 100:
                    bad("schema", f"{cw}.{key}={chroma.get(key)!r}（0~100）")
    mix = visual.get("mix_mode")
    if mix:
        _m, err = _enum_get("mix_mode", mix)
        if err:
            bad("schema", f"{where}.mix_mode：{err}")
    bg = visual.get("background")
    if bg is not None:
        bw = f"{where}.background"
        if not isinstance(bg, dict):
            bad("schema", f"{bw} 应为对象 {{type,blur,color}}")
        else:
            btype = str(bg.get("type") or "").strip().lower()
            if btype not in ("blur", "color"):
                bad("schema", f"{bw}.type={bg.get('type')!r}（blur/color）")
            if bg.get("blur") is not None:
                blur_v = _num(bg.get("blur"))
                if blur_v is None or not 0 <= blur_v <= 1:
                    bad("schema", f"{bw}.blur={bg.get('blur')!r}（0~1）")
            if bg.get("color") is not None and not re.fullmatch(
                    r"#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?", str(bg.get("color")).strip()):
                bad("schema", f"{bw}.color={bg.get('color')!r}（#RRGGBB 或 #RRGGBBAA）")
    beauty = visual.get("beauty")
    if beauty is not None:
        if not isinstance(beauty, list) or not beauty:
            bad("schema", f"{where}.beauty 应为非空数组")
        else:
            for j, item in enumerate(beauty):
                bw = f"{where}.beauty[{j}]"
                if not isinstance(item, dict):
                    bad("schema", f"{bw} 不是对象")
                    continue
                if not re.fullmatch(r"\d{15,20}", str(item.get("effect_id") or "").strip()):
                    bad("schema", f"{bw}.effect_id={item.get('effect_id')!r}"
                                  "（19 位数字 id，读 references/beauty-panel.md）")
                et = _num(item.get("effect_type"))
                if et is None or int(et) not in _BEAUTY_CATEGORY:
                    bad("schema", f"{bw}.effect_type={item.get('effect_type')!r}"
                                  "（20 美型 / 21 美颜 / 22 美妆 / 23 美体 / 24 手动）")
                iv = _num(item.get("intensity"), 50.0)
                if iv is None or not 0 <= iv <= 100:
                    bad("schema", f"{bw}.intensity={item.get('intensity')!r}（0~100）")
                for key in ("intensity_key", "adjust_name", "category_id"):
                    if item.get(key) is not None and not isinstance(item.get(key), str):
                        bad("schema", f"{bw}.{key}={item.get(key)!r}（应为字符串）")
    return probs


def _num(value, default=None):
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def _spec_facts_index(facts) -> dict:
    """素材名 → 事实条目（忽略大小写；重名时只认精确名）。"""
    index = {}
    for m in (facts or {}).get("materials") or []:
        name = str(m.get("name") or "")
        if not name:
            continue
        index.setdefault(name, m)
        index.setdefault(name.lower(), m)
    return index


def _shot_spans(shots) -> "list[tuple[int, int]]":
    """每个镜头的 (源入 µs, 成片时长 µs)，源区间 ÷ 速度。"""
    out = []
    for shot in shots or []:
        src_in = _num(shot.get("src_in"), 0.0) or 0.0
        src_out = _num(shot.get("src_out"), 0.0) or 0.0
        visual = shot.get("visual") if isinstance(shot.get("visual"), dict) else {}
        speed = _num(visual.get("speed"), 1.0) or 1.0
        if speed <= 0:
            speed = 1.0
        out.append((int(round(src_in * 1e6)),
                    max(0, int(round((src_out - src_in) / speed * 1e6)))))
    return out


def _spec_problems(spec, facts) -> "list[tuple[str, str]]":
    """编译前的结构校验（json 由 load_spec 负责）。空列表 = 可编译。"""
    probs: "list[tuple[str, str]]" = []

    def bad(check: str, msg: str) -> None:
        probs.append((check, msg))

    if not isinstance(spec, dict):
        return [("json", "spec 不是 JSON 对象")]
    if _num(spec.get("version")) not in (1, 1.0):
        bad("schema", f"version={spec.get('version')!r}（只认 1）")
    g = spec.get("globals") if isinstance(spec.get("globals"), dict) else {}
    canvas = g.get("canvas") if isinstance(g.get("canvas"), dict) else {}
    width, height = _num(canvas.get("width")), _num(canvas.get("height"))
    fps = _num(canvas.get("fps"), 30.0) or 30.0
    if not width or not height or width <= 0 or height <= 0:
        bad("schema", f"globals.canvas={canvas!r}（width/height 必须 > 0）")
    if fps <= 0:
        bad("schema", f"globals.canvas.fps={canvas.get('fps')!r}（必须 > 0）")
    duration_s = _num(g.get("duration_s"), 0.0) or 0.0
    if duration_s <= 0:
        bad("schema", f"globals.duration_s={g.get('duration_s')!r}（必须 > 0）")

    bgm = g.get("bgm") if isinstance(g.get("bgm"), dict) else {"mode": "none"}
    mode = str(bgm.get("mode") or "none").strip().lower()
    if mode not in ("none", "local", "material"):
        bad("schema", f"globals.bgm.mode={bgm.get('mode')!r}（只认 none/local/material）")
    elif mode != "none":
        if not str(bgm.get("file") or "").strip():
            bad("schema", f"globals.bgm.mode={mode} 但 bgm.file 为空")
        in_s = _num(bgm.get("in_s"), 0.0) or 0.0
        out_s = _num(bgm.get("out_s"), 0.0) or 0.0
        vol = _num(bgm.get("volume"), 0.6)
        if in_s < 0 or out_s <= in_s:
            bad("schema", f"globals.bgm.in_s/out_s={in_s:g}/{out_s:g}（要求 0 ≤ in_s < out_s）")
        if vol is None or not 0 <= vol <= 1.5:
            bad("schema", f"globals.bgm.volume={bgm.get('volume')!r}（0~1.5）")
        for key in ("fade_in_s", "fade_out_s"):
            if bgm.get(key) is not None:
                fv = _num(bgm.get(key))
                if fv is None or fv < 0:
                    bad("schema", f"globals.bgm.{key}={bgm.get(key)!r}（≥ 0 秒）")
        fin = _num(bgm.get("fade_in_s"), 0.0) or 0.0
        fout = _num(bgm.get("fade_out_s"), 0.0) or 0.0
        if fin + fout > (out_s - in_s) + 1e-6:
            bad("schema", f"globals.bgm 淡入+淡出 {fin + fout:g}s 超过音乐区间 {out_s - in_s:g}s")
        beffects = bgm.get("effects")
        if beffects is not None:
            if not isinstance(beffects, list):
                bad("schema", "globals.bgm.effects 应为数组 [{type, params}]")
            else:
                for j, eff in enumerate(beffects):
                    ew = f"globals.bgm.effects[{j}]"
                    if not isinstance(eff, dict) or not str(eff.get("type") or "").strip():
                        bad("schema", f"{ew} 应为 {{type, params}}，且 type 非空")
                        continue
                    _m, err = _audio_effect_get(eff.get("type"))
                    if err:
                        bad("schema", f"{ew}.type：{err}")
                    params = eff.get("params")
                    if params is not None:
                        if not isinstance(params, list):
                            bad("schema", f"{ew}.params 应为数组（0~100 的数字，可含 null）")
                        else:
                            for k, pval in enumerate(params):
                                if pval is None:
                                    continue
                                pv = _num(pval)
                                if pv is None or not 0 <= pv <= 100:
                                    bad("schema", f"{ew}.params[{k}]={pval!r}（0~100 或 null）")
        if out_s - in_s > duration_s + 0.05:
            bad("timeline", f"BGM 区间 {out_s - in_s:.2f}s 超过成片 {duration_s:.2f}s")

    shots = spec.get("shots")
    if not isinstance(shots, list) or not shots:
        bad("schema", "shots 必须是非空数组")
        return probs

    index = _spec_facts_index(facts)
    seen_ids = set()
    spans = _shot_spans(shots)
    for i, shot in enumerate(shots):
        where = f"shots[{i}]"
        if not isinstance(shot, dict):
            bad("schema", f"{where} 不是对象")
            continue
        sid = shot.get("id", i + 1)
        if sid in seen_ids:
            bad("schema", f"{where}.id={sid!r} 重复")
        seen_ids.add(sid)
        mat_name = str(shot.get("material") or "").strip()
        mat = index.get(mat_name) or index.get(mat_name.lower())
        if not mat_name or mat is None:
            bad("materials", f"{where}.material={mat_name or '空'!r} 不在素材事实里")
        src_in = _num(shot.get("src_in"))
        src_out = _num(shot.get("src_out"))
        if src_in is None or src_out is None or src_in < 0 or src_out <= src_in:
            bad("schema", f"{where} src_in/src_out={shot.get('src_in')!r}/{shot.get('src_out')!r}"
                          "（要求 0 ≤ src_in < src_out）")
        elif mat is not None and mat.get("kind") in ("video", "audio"):
            dur = _num(mat.get("duration")) or 0.0
            if dur and src_out > dur / 1e6 + 0.05:
                bad("materials", f"{where} src_out={src_out:g}s 超出素材时长 {dur / 1e6:.2f}s")

        visual = shot.get("visual") if isinstance(shot.get("visual"), dict) else {}
        speed = _num(visual.get("speed"), 1.0) or 1.0
        if speed <= 0:
            bad("schema", f"{where}.visual.speed={visual.get('speed')!r}（必须 > 0）")
        for key, family in (("filter", "filter"), ("transition_out", "transition")):
            val = visual.get(key)
            if val:
                _m, err = _enum_get(family, val)
                if err:
                    bad("schema", f"{where}.visual.{key}：{err}")
        if visual.get("effect"):
            _m, err = _effect_get(visual.get("effect"))
            if err:
                bad("schema", f"{where}.visual.effect：{err}")
        fint = visual.get("filter_intensity")
        if fint is not None:
            fint_v = _num(fint)
            if fint_v is None or not 0 <= fint_v <= 100:
                bad("schema", f"{where}.visual.filter_intensity={fint!r}（0~100）")
        probs.extend(_visual_extras_problems(visual, f"{where}.visual"))
        anim = visual.get("anim") if isinstance(visual.get("anim"), dict) else {}
        if anim.get("group") and (anim.get("intro") or anim.get("outro")):
            bad("schema", f"{where}.visual.anim：组合动画与入场/出场互斥")
        for key, family in (("intro", "intro"), ("outro", "outro"), ("group", "group")):
            if anim.get(key):
                _m, err = _enum_get(family, anim.get(key))
                if err:
                    bad("schema", f"{where}.visual.anim.{key}：{err}")
        mask = visual.get("mask")
        if isinstance(mask, dict) and mask.get("type"):
            _m, err = _enum_get("mask", mask.get("type"))
            if err:
                bad("schema", f"{where}.visual.mask.type：{err}")
        fade = visual.get("fade")
        if isinstance(fade, dict):
            fin, fout = _num(fade.get("in_s"), 0.0), _num(fade.get("out_s"), 0.0)
            if (fin or 0) < 0 or (fout or 0) < 0:
                bad("schema", f"{where}.visual.fade 的 in_s/out_s 不能为负")
        pos = visual.get("position")
        if pos is not None and (not isinstance(pos, list) or len(pos) != 2
                                or _num(pos[0]) is None or _num(pos[1]) is None):
            bad("schema", f"{where}.visual.position 应为 [x, y] 数字")
        flip = visual.get("flip")
        if flip is not None:
            if not isinstance(flip, dict):
                bad("schema", f"{where}.visual.flip 应为对象 {{h, v}}")
            else:
                unknown = [k for k in flip if k not in ("h", "v")]
                if unknown:
                    bad("schema", f"{where}.visual.flip 不认识的键 {unknown}（只认 h / v）")
                for key in ("h", "v"):
                    if key in flip and not isinstance(flip[key], bool):
                        bad("schema", f"{where}.visual.flip.{key}={flip[key]!r}（必须是 true/false）")

        shot_dur_us = spans[i][1]
        if shot_dur_us <= 0:
            bad("zero_length", f"{where} 折算后时长 ≤ 0")
        shot_dur = shot_dur_us / 1e6
        # ── P0 承载位：visual.transition（与旧 transition_out 二选一）──────────────
        trans_obj = visual.get("transition")
        if trans_obj is not None:
            if not isinstance(trans_obj, dict):
                bad("schema", f"{where}.visual.transition 应为对象 {{type, duration_s}}")
            else:
                if visual.get("transition_out"):
                    bad("schema", f"{where} 同时写了 visual.transition_out 与 visual.transition（二选一）")
                tname = trans_obj.get("type")
                if not str(tname or "").strip():
                    bad("schema", f"{where}.visual.transition 缺 type")
                else:
                    _m, err = _enum_get("transition", tname)
                    if err:
                        bad("schema", f"{where}.visual.transition.type：{err}")
                if trans_obj.get("duration_s") is not None:
                    dv = _num(trans_obj.get("duration_s"))
                    if dv is None or dv <= 0:
                        bad("schema", f"{where}.visual.transition.duration_s={trans_obj.get('duration_s')!r}"
                                      "（必须 > 0）")
                    elif i < len(shots) - 1:
                        cap = min(spans[i][1], spans[i + 1][1]) / 2 / 1e6
                        if dv < 0.1 or dv > cap + 1e-9:
                            bad("schema", f"{where}.visual.transition.duration_s={dv:g}"
                                          f"（0.1 ~ {cap:.2f}，取相邻两镜较短者的一半）")
        # ── P0 承载位：visual.keyframes（镜内相对秒；常量请用 visual.adjust）────────
        kfs = visual.get("keyframes")
        if kfs is not None:
            if not isinstance(kfs, list) or not kfs:
                bad("schema", f"{where}.visual.keyframes 应为非空数组")
            else:
                groups: dict = {}
                for j, kf in enumerate(kfs):
                    kw = f"{where}.visual.keyframes[{j}]"
                    if not isinstance(kf, dict):
                        bad("schema", f"{kw} 不是对象")
                        continue
                    prop = str(kf.get("prop") or "").strip()
                    t_v = _num(kf.get("t"))
                    val_v = _num(kf.get("value"))
                    if prop not in _KEYFRAME_LIMITS:
                        bad("schema", f"{kw}.prop={prop or '空'!r}（可写：{'/'.join(_KEYFRAME_PROPS)}；"
                                      "缩放写 scale_x+scale_y，⛔ 不写 uniform_scale）")
                        continue
                    if t_v is None or val_v is None:
                        bad("schema", f"{kw} 的 t/value 必须是数字")
                        continue
                    lo, hi = _KEYFRAME_LIMITS[prop]
                    if not lo <= val_v <= hi:
                        bad("schema", f"{kw}.value={val_v:g} 超出 {prop} 值域 {lo:g}~{hi:g}")
                    if t_v < 0 or t_v > shot_dur + 1e-3:
                        bad("schema", f"{kw}.t={t_v:g} 必须落在镜头 0~{shot_dur:.2f}s 内")
                    groups.setdefault(prop, []).append(t_v)
                for prop, ts_list in groups.items():
                    if len(ts_list) < 2:
                        bad("schema", f"{where}.visual.keyframes.{prop} 只有 1 个点"
                                      "（常量用 visual.adjust，或用两点夹住）")
                    us = [int(round(float(x) * 1e6)) for x in ts_list]
                    if len(set(us)) != len(us):
                        bad("schema", f"{where}.visual.keyframes.{prop} 有重复时间点（按微秒舍入后相等）")
                    elif us != sorted(us):
                        bad("schema", f"{where}.visual.keyframes.{prop} 的 t 必须递增")
                # 同一属性的另一来源必须缺省/中性（否则两处值谁生效说不清）
                scale_v = _num(visual.get("scale"), 1.0)
                if ("scale_x" in groups or "scale_y" in groups) and scale_v is not None \
                        and abs(scale_v - 1.0) > 1e-9:
                    bad("schema", f"{where} 同时写了 visual.scale={scale_v:g} 与 scale_* 关键帧（二选一）")
                pos_v = visual.get("position")
                if ("position_x" in groups or "position_y" in groups) and isinstance(pos_v, list) \
                        and len(pos_v) == 2:
                    if (_num(pos_v[0], 0.0) or 0.0) != 0.0 or (_num(pos_v[1], 0.0) or 0.0) != 0.0:
                        bad("schema", f"{where} 同时写了 visual.position={pos_v!r} 与 position_* 关键帧（二选一）")
                audio_v = shot.get("audio") if isinstance(shot.get("audio"), dict) else {}
                src_v = str(audio_v.get("source") or "original").strip().lower()
                vol_v = _num(audio_v.get("volume"), 1.0)
                if "volume" in groups:
                    if src_v in ("mute", "none", "静音"):
                        bad("schema", f"{where} audio.source={src_v} 时不能写 volume 关键帧")
                    elif vol_v is not None and abs(float(vol_v) - 1.0) > 1e-9:
                        bad("schema", f"{where} 同时写了 audio.volume={vol_v:g} 与 volume 关键帧（二选一）")
                adjust_v = visual.get("adjust") if isinstance(visual.get("adjust"), dict) else {}
                for prop in ("brightness", "contrast", "saturation"):
                    if prop in groups and adjust_v.get(prop) is not None:
                        bad("schema", f"{where} visual.adjust.{prop} 与 {prop} 关键帧同时出现（二选一）")
        texts = shot.get("text")
        if isinstance(texts, list):
            for j, t in enumerate(texts):
                if not isinstance(t, dict) or not str(t.get("content") or "").strip():
                    bad("schema", f"{where}.text[{j}] content 为空")
                    continue
                ts, te = _num(t.get("start_s")), _num(t.get("end_s"))
                if ts is None or te is None or ts < 0 or te <= ts or te > shot_dur + 0.02:
                    bad("timeline", f"{where}.text[{j}] {ts}/{te} 必须落在镜头 0~{shot_dur:.2f}s 内")
                tanim = t.get("anim") if isinstance(t.get("anim"), dict) else {}
                for key, family in (("intro", "text_intro"), ("outro", "text_outro"),
                                    ("loop", "text_loop")):
                    if tanim.get(key):
                        _m, err = _enum_get(family, tanim.get(key))
                        if err:
                            bad("schema", f"{where}.text[{j}].anim.{key}：{err}")
                style = t.get("style")
                if style is not None:
                    sw = f"{where}.text[{j}].style"
                    if not isinstance(style, dict):
                        bad("schema", f"{sw} 应为对象")
                    else:
                        unknown = [k for k in style if k not in _TEXT_STYLE_KEYS]
                        if unknown:
                            bad("schema", f"{sw} 不认识的键 {unknown}"
                                          f"（可用：{'/'.join(_TEXT_STYLE_KEYS)}）")
                        if "size" in style:
                            size_v = _num(style.get("size"))
                            if size_v is None or not 3 <= size_v <= 30:
                                bad("schema", f"{sw}.size={style.get('size')!r}（3~30）")
                        color = style.get("color")
                        if color is not None:
                            ok_color = isinstance(color, list) and len(color) == 3
                            if ok_color:
                                vals = [_num(c) for c in color]
                                ok_color = all(v is not None and 0 <= v <= 1 for v in vals)
                            if not ok_color:
                                bad("schema", f"{sw}.color 需 [r,g,b] 三个 0~1 数字")
                        if "align" in style:
                            align_v = _num(style.get("align"))
                            if align_v is None or align_v not in (0, 1, 2):
                                bad("schema", f"{sw}.align={style.get('align')!r}（0/1/2）")
                        if "alpha" in style:
                            alpha_v = _num(style.get("alpha"))
                            if alpha_v is None or not 0 <= alpha_v <= 1:
                                bad("schema", f"{sw}.alpha={style.get('alpha')!r}（0~1）")
                        for key in ("bold", "italic", "underline", "vertical"):
                            if key in style and not isinstance(style.get(key), bool):
                                bad("schema", f"{sw}.{key} 必须是 true/false")
                tw = f"{where}.text[{j}]"
                if t.get("font"):
                    _m, err = _enum_get("font", t.get("font"))
                    if err:
                        bad("schema", f"{tw}.font：{err}")
                if t.get("effect") is not None and not re.fullmatch(
                        r"\d{15,20}", str(t.get("effect") or "").strip()):
                    bad("schema", f"{tw}.effect={t.get('effect')!r}"
                                  "（花字 19 位 id，读 references/huazi-panel.md）")
                bubble = t.get("bubble")
                if bubble is not None:
                    if not isinstance(bubble, dict):
                        bad("schema", f"{tw}.bubble 应为对象 {{effect_id, resource_id}}")
                    else:
                        for key in ("effect_id", "resource_id"):
                            if key in bubble and not re.fullmatch(
                                    r"\d{15,20}", str(bubble.get(key) or "").strip()):
                                bad("schema", f"{tw}.bubble.{key}={bubble.get(key)!r}"
                                              "（19 位数字 id，读 references/bubble-panel.md）")
                        if not str(bubble.get("effect_id") or "").strip():
                            bad("schema", f"{tw}.bubble 缺 effect_id")
                border = t.get("border")
                if border is not None:
                    if not isinstance(border, dict):
                        bad("schema", f"{tw}.border 应为对象 {{alpha,color,width}}")
                    else:
                        if border.get("width") is not None:
                            v = _num(border.get("width"))
                            if v is None or not 0 <= v <= 100:
                                bad("schema", f"{tw}.border.width={border.get('width')!r}（0~100）")
                        if border.get("alpha") is not None:
                            v = _num(border.get("alpha"))
                            if v is None or not 0 <= v <= 1:
                                bad("schema", f"{tw}.border.alpha={border.get('alpha')!r}（0~1）")
                        c = border.get("color")
                        if c is not None and not (isinstance(c, list) and len(c) == 3
                                                  and all(_num(x) is not None and 0 <= _num(x) <= 1 for x in c)):
                            bad("schema", f"{tw}.border.color 需 [r,g,b] 三个 0~1 数字")
                tbg = t.get("background")
                if tbg is not None:
                    if not isinstance(tbg, dict):
                        bad("schema", f"{tw}.background 应为对象")
                    else:
                        if not str(tbg.get("color") or "").strip():
                            bad("schema", f"{tw}.background 缺 color（#RRGGBB）")
                        elif not re.fullmatch(r"#[0-9a-fA-F]{6}", str(tbg.get("color")).strip()):
                            bad("schema", f"{tw}.background.color={tbg.get('color')!r}（#RRGGBB）")
                        if tbg.get("style") is not None and _num(tbg.get("style")) not in (1, 2):
                            bad("schema", f"{tw}.background.style={tbg.get('style')!r}（1/2）")
                        for key in ("alpha", "round_radius", "height", "width",
                                    "horizontal_offset", "vertical_offset"):
                            if tbg.get(key) is None:
                                continue
                            v = _num(tbg.get(key))
                            if v is None or not 0 <= v <= 1:
                                bad("schema", f"{tw}.background.{key}={tbg.get(key)!r}（0~1）")
                shadow = t.get("shadow")
                if shadow is not None:
                    if not isinstance(shadow, dict):
                        bad("schema", f"{tw}.shadow 应为对象")
                    else:
                        c = shadow.get("color")
                        if c is not None and not (isinstance(c, list) and len(c) == 3
                                                  and all(_num(x) is not None and 0 <= _num(x) <= 1 for x in c)):
                            bad("schema", f"{tw}.shadow.color 需 [r,g,b] 三个 0~1 数字")
                        if shadow.get("alpha") is not None:
                            v = _num(shadow.get("alpha"))
                            if v is None or not 0 <= v <= 1:
                                bad("schema", f"{tw}.shadow.alpha={shadow.get('alpha')!r}（0~1）")
                        for key in ("diffuse", "distance"):
                            if shadow.get(key) is not None:
                                v = _num(shadow.get(key))
                                if v is None or not 0 <= v <= 100:
                                    bad("schema", f"{tw}.shadow.{key}={shadow.get(key)!r}（0~100）")
                        if shadow.get("angle") is not None:
                            v = _num(shadow.get("angle"))
                            if v is None or not -180 <= v <= 180:
                                bad("schema", f"{tw}.shadow.angle={shadow.get('angle')!r}（-180~180）")
        layers = shot.get("layers")
        if isinstance(layers, list):
            for j, layer in enumerate(layers):
                if not isinstance(layer, dict):
                    bad("schema", f"{where}.layers[{j}] 不是对象")
                    continue
                lm = str(layer.get("material") or "").strip()
                if layer.get("type") in ("pip", "split") and lm:
                    if index.get(lm) is None and index.get(lm.lower()) is None:
                        bad("materials", f"{where}.layers[{j}].material={lm!r} 不在素材事实里")
                lflip = layer.get("flip")
                if lflip is not None:
                    if not isinstance(lflip, dict):
                        bad("schema", f"{where}.layers[{j}].flip 应为对象 {{h, v}}")
                    else:
                        unknown = [k for k in lflip if k not in ("h", "v")]
                        if unknown:
                            bad("schema", f"{where}.layers[{j}].flip 不认识的键 {unknown}（只认 h / v）")
                        for key in ("h", "v"):
                            if key in lflip and not isinstance(lflip[key], bool):
                                bad("schema", f"{where}.layers[{j}].flip.{key}={lflip[key]!r}"
                                              "（必须是 true/false）")
                probs.extend(_visual_extras_problems(layer, f"{where}.layers[{j}]"))
                lkfs = layer.get("keyframes")
                if lkfs is not None:
                    lw = f"{where}.layers[{j}].keyframes"
                    if not isinstance(lkfs, list) or not lkfs:
                        bad("schema", f"{lw} 应为非空数组")
                    else:
                        l_start = _num(layer.get("start_s"), 0.0) or 0.0
                        l_end = _num(layer.get("end_s"), shot_dur)
                        l_end = shot_dur if l_end is None else l_end
                        l_dur = max(0.0, min(l_end, shot_dur) - l_start)
                        lgroups: dict = {}
                        for m, kf in enumerate(lkfs):
                            kw = f"{lw}[{m}]"
                            if not isinstance(kf, dict):
                                bad("schema", f"{kw} 不是对象")
                                continue
                            prop = str(kf.get("prop") or "").strip()
                            t_v = _num(kf.get("t"))
                            val_v = _num(kf.get("value"))
                            if prop not in _KEYFRAME_LIMITS:
                                bad("schema", f"{kw}.prop={prop or '空'!r}"
                                              f"（可写：{'/'.join(_KEYFRAME_PROPS)}；缩放写 scale_x+scale_y）")
                                continue
                            if t_v is None or val_v is None:
                                bad("schema", f"{kw} 的 t/value 必须是数字")
                                continue
                            lo, hi = _KEYFRAME_LIMITS[prop]
                            if not lo <= val_v <= hi:
                                bad("schema", f"{kw}.value={val_v:g} 超出 {prop} 值域 {lo:g}~{hi:g}")
                            if t_v < 0 or t_v > l_dur + 1e-3:
                                bad("schema", f"{kw}.t={t_v:g} 必须落在图层 0~{l_dur:.2f}s 内"
                                              "（图层的 start_s/end_s 镜内相对秒）")
                            lgroups.setdefault(prop, []).append(t_v)
                        for prop, ts_list in lgroups.items():
                            if len(ts_list) < 2:
                                bad("schema", f"{lw}.{prop} 只有 1 个点（常量别用关键帧）")
                            us = [int(round(float(x) * 1e6)) for x in ts_list]
                            if len(set(us)) != len(us):
                                bad("schema", f"{lw}.{prop} 有重复时间点（按微秒舍入后相等）")
                            elif us != sorted(us):
                                bad("schema", f"{lw}.{prop} 的 t 必须递增")
                        lscale = _num(layer.get("scale"))
                        if ("scale_x" in lgroups or "scale_y" in lgroups) and lscale is not None:
                            bad("schema", f"{where}.layers[{j}] 同时写了 scale 与 scale_* 关键帧（二选一）")
                        lpos = layer.get("position")
                        if ("position_x" in lgroups or "position_y" in lgroups) \
                                and isinstance(lpos, list) and len(lpos) == 2:
                            if (_num(lpos[0], 0.0) or 0.0) != 0.0 or (_num(lpos[1], 0.0) or 0.0) != 0.0:
                                bad("schema", f"{where}.layers[{j}] 同时写了 position 与 position_* 关键帧"
                                              "（二选一）")

    stickers = spec.get("stickers")
    if stickers is not None:
        if not isinstance(stickers, list):
            bad("schema", f"stickers={type(stickers).__name__} 应为数组")
        else:
            seen_st = set()
            for j, st in enumerate(stickers):
                sw = f"stickers[{j}]"
                if not isinstance(st, dict):
                    bad("schema", f"{sw} 不是对象")
                    continue
                rid = str(st.get("resource_id") or "").strip()
                if not re.fullmatch(r"\d{15,20}", rid):
                    bad("schema", f"{sw}.resource_id={st.get('resource_id')!r}"
                                  "（19 位数字 id，读 references/stickers-panel.md）")
                st_s, st_e = _num(st.get("start_s")), _num(st.get("end_s"))
                if st_s is None or st_e is None or st_s < 0 or st_e <= st_s:
                    bad("schema", f"{sw} start_s/end_s={st.get('start_s')!r}/{st.get('end_s')!r}"
                                  "（0 ≤ start < end）")
                elif st_e > duration_s + 0.02:
                    bad("timeline", f"{sw}.end_s={st_e:g}s 超出成片 {duration_s:g}s")
                if st.get("scale") is not None:
                    sv = _num(st.get("scale"))
                    if sv is None or sv <= 0:
                        bad("schema", f"{sw}.scale={st.get('scale')!r}（必须 > 0）")
                spos = st.get("position")
                if spos is not None and (not isinstance(spos, list) or len(spos) != 2
                                         or _num(spos[0]) is None or _num(spos[1]) is None):
                    bad("schema", f"{sw}.position 应为 [x, y] 数字")
                if st.get("alpha") is not None:
                    av = _num(st.get("alpha"))
                    if av is None or not 0 <= av <= 1:
                        bad("schema", f"{sw}.alpha={st.get('alpha')!r}（0~1）")
                if st.get("rotation") is not None:
                    rv = _num(st.get("rotation"))
                    if rv is None or not -360 <= rv <= 360:
                        bad("schema", f"{sw}.rotation={st.get('rotation')!r}（-360~360）")
                sflip = st.get("flip")
                if sflip is not None:
                    if not isinstance(sflip, dict) or any(k not in ("h", "v") for k in sflip):
                        bad("schema", f"{sw}.flip 应为对象 {{h, v}}")
                    elif any(not isinstance(v, bool) for v in sflip.values()):
                        bad("schema", f"{sw}.flip.h/v 必须是 true/false")
                track_name = str(st.get("track") or "贴纸").strip()
                key = (track_name, rid, round(st_s or 0, 3), round(st_e or 0, 3))
                if key in seen_st:
                    bad("schema", f"{sw} 与前面的贴纸同轨同素材同区间（重复）")
                seen_st.add(key)
                skfs = st.get("keyframes")
                if skfs is not None:
                    kw = f"{sw}.keyframes"
                    if not isinstance(skfs, list) or not skfs:
                        bad("schema", f"{kw} 应为非空数组")
                    else:
                        st_dur = max(0.0, (st_e or 0.0) - (st_s or 0.0))
                        sgroups: dict = {}
                        for m, kf in enumerate(skfs):
                            if not isinstance(kf, dict):
                                bad("schema", f"{kw}[{m}] 不是对象")
                                continue
                            prop = str(kf.get("prop") or "").strip()
                            t_v, val_v = _num(kf.get("t")), _num(kf.get("value"))
                            if prop not in _KEYFRAME_LIMITS:
                                bad("schema", f"{kw}[{m}].prop={prop or '空'!r}"
                                              f"（可写：{'/'.join(_KEYFRAME_PROPS)}）")
                                continue
                            if t_v is None or val_v is None:
                                bad("schema", f"{kw}[{m}] 的 t/value 必须是数字")
                                continue
                            lo, hi = _KEYFRAME_LIMITS[prop]
                            if not lo <= val_v <= hi:
                                bad("schema", f"{kw}[{m}].value={val_v:g} 超出 {prop} 值域 {lo:g}~{hi:g}")
                            if t_v < 0 or t_v > st_dur + 1e-3:
                                bad("schema", f"{kw}[{m}].t={t_v:g} 必须落在贴纸 0~{st_dur:.2f}s 内")
                            sgroups.setdefault(prop, []).append(t_v)
                        for prop, ts_list in sgroups.items():
                            if len(ts_list) < 2:
                                bad("schema", f"{kw}.{prop} 只有 1 个点（常量别用关键帧）")
                            us = [int(round(float(x) * 1e6)) for x in ts_list]
                            if len(set(us)) != len(us):
                                bad("schema", f"{kw}.{prop} 有重复时间点")
                            elif us != sorted(us):
                                bad("schema", f"{kw}.{prop} 的 t 必须递增")

    sub = spec.get("subtitles")
    if sub is not None:
        if not isinstance(sub, dict):
            bad("schema", "subtitles 应为对象 {srt, track, offset_s, position_y, style}")
        elif not str(sub.get("srt") or "").strip():
            bad("schema", "subtitles.srt 为空（写素材名＝用事实里已切好的字幕，或写 .srt 路径）")
        else:
            srt_raw = str(sub.get("srt")).strip()
            resolved = _resolve_srt(srt_raw, index)
            smat = index.get(srt_raw) or index.get(srt_raw.lower())
            if not resolved:
                bad("materials", f"subtitles.srt={srt_raw!r} 既不是素材事实里的名字，也不是 .srt 路径")
            elif not os.path.isfile(resolved):
                hint = "" if smat is None else "（该素材还没有识别结果 ⇒ 先跑 --speech）"
                bad("materials", f"subtitles.srt={srt_raw!r} 解析到 {resolved}，但文件不存在{hint}")
            if sub.get("offset_s") is not None and _num(sub.get("offset_s")) is None:
                bad("schema", f"subtitles.offset_s={sub.get('offset_s')!r}（数字秒）")
            py = sub.get("position_y")
            if py is not None:
                pyv = _num(py)
                if pyv is None or not -2 <= pyv <= 2:
                    bad("schema", f"subtitles.position_y={py!r}（-2~2；负值在下，字幕常用 -0.8）")
            sstyle = sub.get("style")
            if sstyle is not None:
                if not isinstance(sstyle, dict):
                    bad("schema", "subtitles.style 应为对象")
                else:
                    unknown = [k for k in sstyle if k not in _TEXT_STYLE_KEYS]
                    if unknown:
                        bad("schema", f"subtitles.style 不认识的键 {unknown}"
                                      f"（可用：{'/'.join(_TEXT_STYLE_KEYS)}）")

    total_us = sum(d for _i, d in spans)
    tol_us = int(round(max(0.05, 2.0 / fps) * 1e6))
    if abs(total_us - int(round(duration_s * 1e6))) > tol_us:
        bad("timeline", f"镜头时长合计 {total_us / 1e6:.2f}s ≠ globals.duration_s={duration_s:.2f}s"
                        f"（容差 {tol_us / 1e6:.2f}s；src 区间按 speed 折算后合计要等于成片时长）")
    return probs


def _extract_audio(src: str) -> "tuple[str, str]":
    """视频音轨抽成临时 wav（剪映自带 ffmpeg；⛔ 不 glob、不 pip install）。"""
    import subprocess
    import tempfile

    ff, how = aj_env.find_jianying_ffmpeg()
    if not ff:
        return "", "剪映 ffmpeg 未找到（注册表），无法抽取视频音轨"
    out_dir = os.environ.get("AJ_TMP") or tempfile.mkdtemp(prefix="aj-bgm-")
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError:
        out_dir = tempfile.mkdtemp(prefix="aj-bgm-")
    tag = hashlib.md5(src.encode("utf-8", "ignore")).hexdigest()[:10]
    out = os.path.join(out_dir, f"bgm_{tag}.wav")
    if os.path.isfile(out) and os.path.getsize(out) > 0:
        return out, ""
    try:
        proc = subprocess.run([ff, "-y", "-i", src, "-vn", "-acodec", "pcm_s16le", out],
                              capture_output=True, timeout=180)
    except Exception as exc:                                    # noqa: BLE001
        return "", f"抽轨失败：{type(exc).__name__}: {exc}"
    if proc.returncode != 0 or not os.path.isfile(out):
        tail = (proc.stderr or b"").decode("utf-8", "ignore").strip().splitlines()[-2:]
        return "", f"抽轨失败（{how}）：{' / '.join(tail) or 'ffmpeg rc=' + str(proc.returncode)}"
    return out, ""


def _resolve_bgm(spec, facts):
    """BGM → `(path, in_s, out_s, volume, err)`；material 模式的视频先抽轨。"""
    g = spec.get("globals") if isinstance(spec.get("globals"), dict) else {}
    bgm = g.get("bgm") if isinstance(g.get("bgm"), dict) else {}
    mode = str(bgm.get("mode") or "none").strip().lower()
    if mode == "none":
        return None, 0.0, 0.0, 0.0, ""
    name = str(bgm.get("file") or "").strip()
    in_s = _num(bgm.get("in_s"), 0.0) or 0.0
    out_s = _num(bgm.get("out_s"), 0.0) or 0.0
    vol = _num(bgm.get("volume"), 0.6)
    if mode == "local":
        songs = ((facts or {}).get("local_bgm") or {}).get("songs") or []
        hit = None
        for s in songs:
            audio = str(s.get("audio") or "")
            if (str(s.get("name") or "") == name or Path(audio).name == name
                    or Path(audio).stem == name):
                hit = s
                break
        if not hit:
            listed = "、".join(str(s.get("name") or Path(str(s.get("audio") or "")).name)
                              for s in songs[:8]) or "无"
            return None, 0.0, 0.0, 0.0, f"本机曲库里没有「{name}」；可用：{listed}"
        path = str(hit.get("audio") or "")
        if not out_s:
            out_s = min(_num(hit.get("duration_s"), 0.0) or in_s, in_s + 1.0)
        return path, in_s, out_s, vol, ""

    index = _spec_facts_index(facts)
    mat = index.get(name) or index.get(name.lower())
    if mat is None:
        return None, 0.0, 0.0, 0.0, f"BGM 素材「{name}」不在素材事实里"
    path = str(mat.get("path") or "")
    if mat.get("kind") == "video":
        path, err = _extract_audio(path)
        if err:
            return None, 0.0, 0.0, 0.0, err
    if not out_s:
        out_s = min((_num(mat.get("duration"), 0.0) or 0.0) / 1e6 or in_s, in_s + 1.0)
    return path, in_s, out_s, vol, ""


def _resolve_srt(value, index: dict) -> str:
    """`subtitles.srt` → 真实 SRT 路径：素材名走事实里 `speech.srt_path`，否则认 `.srt` 路径。"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    mat = index.get(raw) or index.get(raw.lower())
    if mat is not None:
        sp = mat.get("speech") if isinstance(mat.get("speech"), dict) else {}
        return str(sp.get("srt_path") or "")
    if raw.lower().endswith(".srt"):
        return raw if os.path.isabs(raw) else os.path.abspath(raw)
    return ""


def _spec_name(spec, facts_path: str) -> str:
    """草稿名：spec 显式给 > 用户原话里的「草稿名用 X」 > 时间戳。"""
    g = spec.get("globals") if isinstance(spec.get("globals"), dict) else {}
    name = str(spec.get("draft_name") or g.get("draft_name") or "").strip()
    if not name:
        req = _host_request(facts_path)
        m = re.search(r"草稿名(?:用|叫|为|是)?\s*[「\"“']?([^\s，。；;,.！!？?」\"”']{1,40})", req or "")
        if m:
            name = m.group(1)
    if not name:
        name = "AJ草稿-" + time.strftime("%m%d-%H%M")
    name = re.sub(r'[\\/:*?"<>|]', "_", name).strip(" .") or "AJ草稿"
    return name[:60]


def _build_draft_from_spec(spec, facts, facts_path: str, captured: list) -> None:
    """按 spec 生成并保存草稿（调用前 `_spec_problems` 必须为空）。"""
    from pyJianYingDraft import (
        AudioMaterial, AudioSegment, ClipSettings, CropSettings, DraftFolder, KeyframeProperty,
        StickerSegment, TextBackground, TextBorder, TextSegment, TextShadow,
        TextStyle, TrackSpec, TrackType, VideoMaterial, VideoSegment, trange,
    )

    g = spec.get("globals") if isinstance(spec.get("globals"), dict) else {}
    canvas = g.get("canvas") if isinstance(g.get("canvas"), dict) else {}
    width = int(_num(canvas.get("width"), 1080) or 1080)
    height = int(_num(canvas.get("height"), 1920) or 1920)
    fps = int(_num(canvas.get("fps"), 30) or 30)

    folder = DraftFolder(aj_env.resolve_draft_folder())
    name = _spec_name(spec, facts_path)
    args, kw, renamed = _version_draft_name(folder, [name], {"width": width, "height": height})
    kw.setdefault("fps", fps)
    draft = folder.create_draft(*args, **kw)
    captured.append((folder, renamed or name, draft))

    _patch_video_material_local_id()
    _patch_register_speed_refs()
    if _DRY:
        _install_dry_save()

    draft.append_track(TrackSpec(TrackType.video, _MAIN_TRACK))
    index = _spec_facts_index(facts)
    shots = spec.get("shots") or []
    spans = _shot_spans(shots)

    vcache: dict = {}

    def video_material(path: str, crop: dict = None):
        key = os.path.normcase(os.path.abspath(path))
        if crop:
            key += "|" + "|".join(f"{k}={_num(v, 0.0) or 0.0}"
                                  for k, v in sorted(crop.items()))
        if key not in vcache:
            if crop:
                vcache[key] = VideoMaterial(path, crop_settings=CropSettings(
                    **{k: _num(v, 0.0) or 0.0 for k, v in crop.items()}))
            else:
                vcache[key] = VideoMaterial(path)
        return vcache[key]

    cursor = 0
    for i, shot in enumerate(shots):
        mat_name = str(shot.get("material") or "").strip()
        mat = index.get(mat_name) or index.get(mat_name.lower())
        path = str((mat or {}).get("path") or "")
        visual = shot.get("visual") if isinstance(shot.get("visual"), dict) else {}
        src_in_us, dur_us = spans[i]
        speed = _num(visual.get("speed"), 1.0) or 1.0
        if speed <= 0:                                   # 与 _shot_spans 同口径
            speed = 1.0
        # 库语义：target.duration = source.duration / speed（覆盖传入的 target 时长）
        # ⇒ source 必须给**原始**区间，否则变速被折算两次（0.5 速变 0.25 速）。
        span_us = max(0, int(round(
            (_num(shot.get("src_out"), 0.0) - _num(shot.get("src_in"), 0.0)) * 1e6)))
        scale = _num(visual.get("scale"), 1.0)
        scale = 1.0 if scale is None else scale
        pos = visual.get("position") or [0, 0]
        flip = visual.get("flip") if isinstance(visual.get("flip"), dict) else {}
        audio = shot.get("audio") if isinstance(shot.get("audio"), dict) else {}
        source = str(audio.get("source") or "original").strip().lower()
        if source in ("mute", "none", "静音"):
            volume = 0.0
        else:
            volume = _num(audio.get("volume"), 1.0)
            volume = 1.0 if volume is None else max(0.0, float(volume))
        seg = VideoSegment(
            video_material(path, visual.get("crop") if isinstance(visual.get("crop"), dict) else None),
            trange(cursor, dur_us),
            source_timerange=trange(src_in_us, span_us),
            speed=speed,
            volume=volume,
            clip_settings=ClipSettings(scale_x=scale, scale_y=scale,
                                       transform_x=_num(pos[0], 0.0) or 0.0,
                                       transform_y=_num(pos[1], 0.0) or 0.0,
                                       flip_horizontal=bool(flip.get("h")),
                                       flip_vertical=bool(flip.get("v"))))
        anim = visual.get("anim") if isinstance(visual.get("anim"), dict) else {}
        for key, family in (("intro", "intro"), ("outro", "outro"), ("group", "group")):
            if anim.get(key):
                member, _e = _enum_get(family, anim.get(key))
                if member is not None:
                    seg.add_animation(member)
        mask = visual.get("mask")
        if isinstance(mask, dict) and mask.get("type"):
            member, _e = _enum_get("mask", mask.get("type"))
            if member is not None:
                args_mask = {}
                for key in ("center_x", "center_y", "size", "rotation", "feather",
                            "rect_width", "round_corner"):
                    if mask.get(key) is not None:
                        args_mask[key] = _num(mask.get(key), 0.0)
                if mask.get("invert"):
                    args_mask["invert"] = True
                seg.add_mask(member, **args_mask)
        fade = visual.get("fade")
        if isinstance(fade, dict):
            fin = _num(fade.get("in_s"), 0.0) or 0.0
            fout = _num(fade.get("out_s"), 0.0) or 0.0
            if fin > 0 or fout > 0:
                seg.add_fade(int(round(fin * 1e6)), int(round(fout * 1e6)))
        adjust = visual.get("adjust")
        if isinstance(adjust, dict):
            for key, prop in (("brightness", KeyframeProperty.brightness),
                              ("contrast", KeyframeProperty.contrast),
                              ("saturation", KeyframeProperty.saturation)):
                val = _num(adjust.get(key))
                if val is None or val == 0:
                    continue
                val = max(-1.0, min(1.0, val))
                seg.add_keyframe(prop, 0, val)
                seg.add_keyframe(prop, max(0, dur_us - 1000), val)
        kfs = visual.get("keyframes")
        if isinstance(kfs, list) and kfs:
            # 逐属性分组；库内部按 time_offset 排序，这里也排一次 ⇒ 同一 spec 落盘顺序固定
            for prop_name in _KEYFRAME_PROPS:
                pts = [kf for kf in kfs if isinstance(kf, dict)
                       and str(kf.get("prop") or "").strip() == prop_name]
                if not pts:
                    continue
                member = getattr(KeyframeProperty, prop_name)
                for kf in sorted(pts, key=lambda x: _num(x.get("t"), 0.0) or 0.0):
                    # 时间基准 = 「镜内相对秒」（2026-11-25 真机截图实测：探针草稿 A 段 src_in=5s、
                    # 关键帧写 0/0.5s，剪映里两个菱形落在 A 段自身 0s 与 0.5s ⇒ 按片段起点计时，
                    # 不按素材起点）。末点与 adjust 同口径钳到 dur-1ms。
                    offset_us = min(int(round((_num(kf.get("t"), 0.0) or 0.0) * 1e6)),
                                    max(0, dur_us - 1000))
                    seg.add_keyframe(member, offset_us, float(_num(kf.get("value"), 0.0) or 0.0))
        trans_obj = visual.get("transition")
        if isinstance(trans_obj, dict) and trans_obj.get("type") and i < len(shots) - 1:
            member, _e = _enum_get("transition", trans_obj.get("type"))
            if member is not None:
                d_s = _num(trans_obj.get("duration_s"))
                seg.add_transition(member, duration=int(round(d_s * 1e6)) if d_s else None)
        elif visual.get("transition_out") and i < len(shots) - 1:
            member, _e = _enum_get("transition", visual.get("transition_out"))
            if member is not None:
                seg.add_transition(member)
        _apply_visual_extras(seg, visual, draft)
        draft.add_segment(seg, _MAIN_TRACK)
        cursor += dur_us

    # 滤镜 / 特效：独立轨道，连续同值合并成一条区间
    filter_runs: list = []
    effect_runs: list = []
    for i, shot in enumerate(shots):
        visual = shot.get("visual") if isinstance(shot.get("visual"), dict) else {}
        start = sum(d for _a, d in spans[:i])
        dur = spans[i][1]
        fint = _num(visual.get("filter_intensity"), 100.0)
        fint = 100.0 if fint is None else max(0.0, min(100.0, fint))
        for runs, val, extra in ((filter_runs, visual.get("filter"), fint),
                                 (effect_runs, visual.get("effect"), None)):
            if not val:
                continue
            if runs and runs[-1]["name"] == val and runs[-1]["end"] == start \
                    and runs[-1].get("intensity") == extra:
                runs[-1]["dur"] += dur
                runs[-1]["end"] = start + dur
            else:
                runs.append({"name": val, "start": start, "dur": dur, "end": start + dur,
                             "intensity": extra})
    if filter_runs:
        draft.append_track(TrackSpec(TrackType.filter, "滤镜"))
        for run in filter_runs:
            member, _e = _enum_get("filter", run["name"])
            if member is not None:
                draft.add_filter(member, trange(run["start"], run["dur"]), "滤镜",
                                 run.get("intensity") if run.get("intensity") is not None else 100.0)
    if effect_runs:
        draft.append_track(TrackSpec(TrackType.effect, "特效"))
        for run in effect_runs:
            member, _e = _effect_get(run["name"])
            if member is not None:
                draft.add_effect(member, trange(run["start"], run["dur"]), "特效")

    # 文字（start_s/end_s 相对镜头起点）
    text_segs = []
    cursor = 0
    for i, shot in enumerate(shots):
        texts = shot.get("text")
        shot_start, dur_us = cursor, spans[i][1]
        cursor += dur_us
        if not isinstance(texts, list):
            continue
        for t in texts:
            if not isinstance(t, dict):
                continue
            content = str(t.get("content") or "").strip()
            if not content:
                continue
            ts = _num(t.get("start_s"), 0.0) or 0.0
            te = _num(t.get("end_s"), 0.0) or 0.0
            role = str(t.get("role") or "body")
            if role == "hook":
                size, bold, ty = 12.0, True, 0.05
            elif role == "subtitle":
                size, bold, ty = 5.0, False, -0.8
            elif role == "cta":
                size, bold, ty = 9.0, True, 0.2
            else:
                size, bold, ty = 7.0, False, -0.5
            # P0：style 只覆盖字体样式；role 决定的位置（transform_y）不动，auto_wrapping 保持默认开
            style_kw = {"size": size, "bold": bold, "align": 1, "auto_wrapping": True}
            style = t.get("style")
            if isinstance(style, dict):
                if "size" in style:
                    style_kw["size"] = _num(style.get("size"), size) or size
                for key in ("bold", "italic", "underline", "vertical"):
                    if key in style:
                        style_kw[key] = bool(style.get(key))
                if isinstance(style.get("color"), list) and len(style["color"]) == 3:
                    style_kw["color"] = tuple(float(_num(c, 0.0) or 0.0) for c in style["color"])
                if "align" in style:
                    style_kw["align"] = int(_num(style.get("align"), 1) or 0)
                if "alpha" in style:
                    style_kw["alpha"] = float(_num(style.get("alpha"), 1.0) or 1.0)
                for key in ("letter_spacing", "line_spacing"):
                    if key in style:
                        style_kw[key] = int(_num(style.get(key), 0) or 0)
            font_member = None
            if t.get("font"):
                font_member, _e = _enum_get("font", t.get("font"))
            border_obj = None
            bd = t.get("border") if isinstance(t.get("border"), dict) else None
            if bd:
                bcolor = bd.get("color") if isinstance(bd.get("color"), list) else [0.0, 0.0, 0.0]
                border_obj = TextBorder(
                    alpha=float(_num(bd.get("alpha"), 1.0) or 0.0),
                    color=tuple(float(_num(c, 0.0) or 0.0) for c in bcolor),
                    width=float(_num(bd.get("width"), 40.0) or 0.0))
            bg_obj = None
            tbg = t.get("background") if isinstance(t.get("background"), dict) else None
            if tbg and tbg.get("color"):
                bg_obj = TextBackground(
                    color=str(tbg.get("color")),
                    style=int(_num(tbg.get("style"), 1) or 1),
                    alpha=float(_num(tbg.get("alpha"), 1.0) or 0.0),
                    round_radius=float(_num(tbg.get("round_radius"), 0.0) or 0.0),
                    height=float(_num(tbg.get("height"), 0.14) or 0.0),
                    width=float(_num(tbg.get("width"), 0.14) or 0.0),
                    horizontal_offset=float(_num(tbg.get("horizontal_offset"), 0.5) or 0.0),
                    vertical_offset=float(_num(tbg.get("vertical_offset"), 0.5) or 0.0))
            shadow_obj = None
            sh = t.get("shadow") if isinstance(t.get("shadow"), dict) else None
            if sh:
                scolor = sh.get("color") if isinstance(sh.get("color"), list) else [0.0, 0.0, 0.0]
                shadow_obj = TextShadow(
                    alpha=float(_num(sh.get("alpha"), 1.0) or 0.0),
                    color=tuple(float(_num(c, 0.0) or 0.0) for c in scolor),
                    diffuse=float(_num(sh.get("diffuse"), 15.0) or 0.0),
                    distance=float(_num(sh.get("distance"), 5.0) or 0.0),
                    angle=float(_num(sh.get("angle"), -45.0) or 0.0))
            seg = TextSegment(content,
                              trange(shot_start + int(round(ts * 1e6)),
                                     max(1, int(round((te - ts) * 1e6)))),
                              font=font_member,
                              style=TextStyle(**style_kw),
                              clip_settings=ClipSettings(transform_y=ty),
                              border=border_obj, background=bg_obj, shadow=shadow_obj)
            if t.get("effect"):
                seg.add_effect(str(t.get("effect")).strip())
            bubble = t.get("bubble")
            if isinstance(bubble, dict) and str(bubble.get("effect_id") or "").strip():
                seg.add_bubble(str(bubble.get("effect_id")).strip(),
                               str(bubble.get("resource_id")
                                   or bubble.get("effect_id")).strip())
            tanim = t.get("anim") if isinstance(t.get("anim"), dict) else {}
            for key, family in (("intro", "text_intro"), ("outro", "text_outro"),
                                ("loop", "text_loop")):
                if tanim.get(key):
                    member, _e = _enum_get(family, tanim.get(key))
                    if member is not None:
                        seg.add_animation(member)
            text_segs.append(seg)
    if text_segs:
        draft.append_track(TrackSpec(TrackType.text, "文字"))
        for seg in text_segs:
            draft.add_segment(seg, "文字")

    # 贴纸（start_s/end_s 是成片时间轴上的绝对秒）
    stickers = spec.get("stickers")
    if isinstance(stickers, list) and stickers:
        by_track: dict = {}
        for st in stickers:
            if not isinstance(st, dict):
                continue
            strack = str(st.get("track") or "贴纸").strip() or "贴纸"
            by_track.setdefault(strack, []).append(st)
        for strack, items in by_track.items():
            draft.append_track(TrackSpec(TrackType.sticker, strack))
            for st in items:
                rid = str(st.get("resource_id") or "").strip()
                st_start = int(round((_num(st.get("start_s"), 0.0) or 0.0) * 1e6))
                st_end = int(round((_num(st.get("end_s"), 0.0) or 0.0) * 1e6))
                if not rid or st_end <= st_start:
                    continue                      # _spec_problems 已挡；兜底跳过
                dur_us = st_end - st_start
                sscale = _num(st.get("scale"), 1.0)
                sscale = 1.0 if sscale is None else sscale
                spos = st.get("position") if isinstance(st.get("position"), list) else [0.0, 0.0]
                sflip = st.get("flip") if isinstance(st.get("flip"), dict) else {}
                salpha = _num(st.get("alpha"), 1.0)
                seg = StickerSegment(
                    rid, trange(st_start, dur_us),
                    clip_settings=ClipSettings(
                        scale_x=sscale, scale_y=sscale,
                        transform_x=_num(spos[0], 0.0) or 0.0,
                        transform_y=_num(spos[1], 0.0) or 0.0,
                        rotation=_num(st.get("rotation"), 0.0) or 0.0,
                        alpha=1.0 if salpha is None else salpha,
                        flip_horizontal=bool(sflip.get("h")),
                        flip_vertical=bool(sflip.get("v"))))
                skfs = st.get("keyframes")
                if isinstance(skfs, list) and skfs:
                    for prop_name in _KEYFRAME_PROPS:
                        pts = [kf for kf in skfs if isinstance(kf, dict)
                               and str(kf.get("prop") or "").strip() == prop_name]
                        if not pts:
                            continue
                        member = getattr(KeyframeProperty, prop_name)
                        for kf in sorted(pts, key=lambda x: _num(x.get("t"), 0.0) or 0.0):
                            offset_us = min(int(round((_num(kf.get("t"), 0.0) or 0.0) * 1e6)),
                                            max(0, dur_us - 1000))
                            seg.add_keyframe(member, offset_us,
                                             float(_num(kf.get("value"), 0.0) or 0.0))
                draft.add_segment(seg, strack)

    # 字幕（SRT 导入）：srt 写素材名 ⇒ 用事实里已切好的 speech.srt_path
    sub = spec.get("subtitles")
    if isinstance(sub, dict) and str(sub.get("srt") or "").strip():
        srt_path = _resolve_srt(sub.get("srt"), index)
        if srt_path and os.path.isfile(srt_path):
            strack = str(sub.get("track") or "字幕").strip() or "字幕"
            sub_style = {"size": 5.0, "align": 1, "auto_wrapping": True}
            sstyle = sub.get("style") if isinstance(sub.get("style"), dict) else {}
            if "size" in sstyle:
                sub_style["size"] = _num(sstyle.get("size"), 5.0) or 5.0
            if isinstance(sstyle.get("color"), list) and len(sstyle["color"]) == 3:
                sub_style["color"] = tuple(float(_num(c, 0.0) or 0.0) for c in sstyle["color"])
            for key in ("bold", "italic", "underline"):
                if key in sstyle:
                    sub_style[key] = bool(sstyle.get(key))
            if "align" in sstyle:
                sub_style["align"] = int(_num(sstyle.get("align"), 1) or 0)
            if "alpha" in sstyle:
                sub_style["alpha"] = float(_num(sstyle.get("alpha"), 1.0) or 0.0)
            py = _num(sub.get("position_y"), -0.8)
            py = -0.8 if py is None else py
            draft.import_srt(
                srt_path, strack,
                time_offset=int(round((_num(sub.get("offset_s"), 0.0) or 0.0) * 1e6)),
                text_style=TextStyle(**sub_style),
                clip_settings=ClipSettings(transform_y=py))
        else:
            aj_report.line("warn", value=(
                f"subtitles srt={sub.get('srt')!r} 解析不到可读的 .srt 文件 ⇒ 跳过字幕"
                "（素材名要先跑 --speech；也可以直接写 .srt 绝对路径）"))

    # BGM
    bgm_path, in_s, out_s, vol, bgm_err = _resolve_bgm(spec, facts)
    if bgm_err:
        raise ValueError(f"BGM：{bgm_err}")
    if bgm_path:
        draft.append_track(TrackSpec(TrackType.audio, "BGM"))
        dur_us = int(round((out_s - in_s) * 1e6))
        seg = AudioSegment(AudioMaterial(bgm_path), trange(0, dur_us),
                           source_timerange=trange(int(round(in_s * 1e6)), dur_us),
                           volume=vol if vol is not None else 0.6)
        gbgm = g.get("bgm") if isinstance(g.get("bgm"), dict) else {}
        bfin = _num(gbgm.get("fade_in_s"), 0.0) or 0.0
        bfout = _num(gbgm.get("fade_out_s"), 0.0) or 0.0
        if bfin > 0 or bfout > 0:
            seg.add_fade(int(round(bfin * 1e6)), int(round(bfout * 1e6)))
        for eff in gbgm.get("effects") or []:
            if not isinstance(eff, dict) or not eff.get("type"):
                continue
            member, _e = _audio_effect_get(eff.get("type"))
            if member is not None:
                params = eff.get("params") if isinstance(eff.get("params"), list) else None
                seg.add_effect(member, params)
        draft.add_segment(seg, "BGM")

    # 叠加层（pip/split）
    _add_spec_layers(draft, spec, facts)
    draft.save()


def _draft_json_problems(path, spec) -> "list[tuple[str, str]]":
    """落盘后的结构六项：json / 素材引用 / 零长度 / 悬空引用 / 时间轴。"""
    probs: "list[tuple[str, str]]" = []
    try:
        content = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except Exception as exc:                                    # noqa: BLE001
        return [("json", f"draft_content.json 读不出：{type(exc).__name__}: {exc}")]
    if not isinstance(content, dict):
        return [("json", "draft_content.json 不是 JSON 对象")]

    ids = set()

    def walk(value):
        if isinstance(value, dict):
            if isinstance(value.get("id"), str):
                ids.add(value["id"])
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(content.get("materials") or {})
    tracks = content.get("tracks") or []
    main_segs = []
    for track in tracks:
        if not isinstance(track, dict):
            continue
        segs = track.get("segments") or []
        if track.get("type") == "video" and track.get("name") == _MAIN_TRACK:
            main_segs = segs
        for seg in segs:
            if not isinstance(seg, dict):
                continue
            mid = seg.get("material_id")
            if mid and mid not in ids:
                probs.append(("materials", f"轨道「{track.get('name')}」的片段引用了不存在的素材 {str(mid)[:8]}…"))
            for ref in seg.get("extra_material_refs") or []:
                if ref not in ids:
                    probs.append(("dangling", f"轨道「{track.get('name')}」引用了未登记的素材 {str(ref)[:8]}…"))
            for key in ("target_timerange", "source_timerange"):
                tr = seg.get(key)
                if isinstance(tr, dict) and int(tr.get("duration") or 0) <= 0:
                    probs.append(("zero_length", f"轨道「{track.get('name')}」的 {key}.duration ≤ 0"))
                    break

    g = spec.get("globals") if isinstance(spec.get("globals"), dict) else {}
    canvas = g.get("canvas") if isinstance(g.get("canvas"), dict) else {}
    cc = content.get("canvas_config") if isinstance(content.get("canvas_config"), dict) else {}
    if cc.get("width") != int(_num(canvas.get("width"), 0) or 0) or \
            cc.get("height") != int(_num(canvas.get("height"), 0) or 0):
        probs.append(("schema", f"草稿画布 {cc.get('width')}x{cc.get('height')} 与 spec "
                                f"{canvas.get('width')}x{canvas.get('height')} 不一致"))

    duration_us = int(content.get("duration") or 0)
    fps = int(_num(canvas.get("fps"), 30) or 30)
    tol_us = max(50000, int(round(2.0 / fps * 1e6)))
    order = sorted(main_segs, key=lambda s: int((s.get("target_timerange") or {}).get("start") or 0))
    expect = 0
    for seg in order:
        tr = seg.get("target_timerange") or {}
        start, dur = int(tr.get("start") or 0), int(tr.get("duration") or 0)
        if start != expect:
            probs.append(("timeline", f"主轨时间轴不连续：片段从 {start / 1e6:.2f}s 开始，"
                                      f"应为 {expect / 1e6:.2f}s"))
            break
        expect = start + dur
    if order and abs(duration_us - expect) > tol_us:
        probs.append(("timeline", f"草稿总时长 {duration_us / 1e6:.2f}s ≠ 主轨结束 {expect / 1e6:.2f}s"))
    spec_us = int(round((_num(g.get("duration_s"), 0.0) or 0.0) * 1e6))
    if spec_us and abs(expect - spec_us) > tol_us:
        probs.append(("timeline", f"主轨合计 {expect / 1e6:.2f}s ≠ spec duration_s {spec_us / 1e6:.2f}s"))
    return probs


def _report_build_checks(problems: "list[tuple[str, str]]", extra: dict | None = None) -> None:
    """六项结构检查逐项打 status；`extra` 里是草稿层结果（draft_saved 等）。"""
    by_check: dict = {}
    for check, msg in problems:
        by_check.setdefault(check, []).append(msg)
    for name in _BUILD_CHECKS:
        msgs = by_check.get(name) or []
        aj_report.check(name, not msgs, "；".join(msgs[:4]))
    for name, (ok, detail) in (extra or {}).items():
        aj_report.check(name, ok, detail)


def _run_build(spec, facts, facts_path: str, captured: list) -> "int | None":
    """`--build` 主路径：校验 → 编译 → 落盘 → 结构六项。返回 None 表示成功。"""
    problems = _spec_problems(spec, facts)
    if problems:
        _report_build_checks(problems)
        aj_report.fail("spec-invalid", count=len(problems))
        return aj_report.EXIT_CHECK_FAILED
    try:
        _build_draft_from_spec(spec, facts, facts_path, captured)
    except Exception as exc:                                    # noqa: BLE001
        aj_report.fail("build-error", detail=f"{type(exc).__name__}: {str(exc)[:300]}")
        traceback.print_exc(file=sys.stderr)
        return aj_report.EXIT_RUNNER_ERROR
    if not captured:
        aj_report.fail("no-draft-created")
        return aj_report.EXIT_RUNNER_ERROR
    extra = {}
    post: "list[tuple[str, str]]" = []
    for folder, name, draft in captured:
        folder_path = str(getattr(folder, "folder_path", ""))
        json_path = (Path(_DRY_SAVED.get(id(draft))) if (_DRY and _DRY_SAVED.get(id(draft)))
                     else Path(folder_path) / name / "draft_content.json")
        post.extend(_draft_json_problems(json_path, spec))
        if _DRY:
            extra["draft_saved"] = (json_path.is_file(), "skipped（dry 不落盘）" if json_path.is_file()
                                    else "dry 里没有 save()")
        else:
            try:
                not_saved = aj_checks.check_draft_saved(folder_path, name, 0.0)
            except Exception as exc:                            # noqa: BLE001
                not_saved = [f"{type(exc).__name__}: {exc}"]
            extra["draft_saved"] = (not not_saved, "；".join(not_saved)[:300])
    _report_build_checks(post, extra)
    if post or not all(ok for ok, _d in extra.values()):
        aj_report.fail("checks-failed", count=len(post))
        return aj_report.EXIT_CHECK_FAILED
    return None


def _injected_globals() -> dict:
    """注入给脚本的初始全局变量（§3 注入契约：草稿目录 DRAFT_FOLDER）。

    ⭐ 通道 B 的四个零 token 变量：`AJ_FACTS`（事实）/ `AJ_BEATS`（拍点）/ `AJ_SAMPLE`（样片画像）
    / `AJ_SPEC`（方案 spec）—— ⛔ 缺失一律注入 `None` 而**不是**空壳 ✓。

    ⚠️ `runpy` 的 `init_globals` **只是初始值** —— 脚本自己的赋值会覆盖它。所以骨架里
    **不能再有** `DRAFT_FOLDER = resolve_draft_folder()`：那一行会无条件盖掉注入值，
    而草稿照样生成成功、一切看起来完全正常 ⇒ 「配了但没生效」（本项目招牌失败模式）。
    SKILL.md §3 的注入契约已经把这一点写成硬约束。

    解析失败时**不注入** `DRAFT_FOLDER`：老脚本自带解析、或写死了目录，仍能照常运行；
    新式脚本会在用到时得到明确的 `NameError` —— 绝不给一个空串，让草稿落到错地方去。
    """
    out = {"resolve_draft_folder": aj_env.resolve_draft_folder}
    # ⭐ §23.141（2026-10-27 外部审查 B）：四个零 token 通道**一律注入** ✓ ——
    #    缺数据时值是 `None` ✓，⛔ **不是"键不存在"** ✗。
    #    旧实现只在"读到事实"那一段里 `out[...] = ...` ⇒ 没有事实 ⇒ 键**根本不存在** ⇒
    #    照文档写 `if AJ_SPEC:` 的脚本直接 `NameError` ✗（而 docstring 一直写着"缺失一律注入 None"✗
    #    ⇒ 注释与代码自相矛盾 ✓）。⛔ 也不给空壳 {} ✗（本项目招牌失败模式 ✓）。
    out["AJ_FACTS"] = None
    out["AJ_BEATS"] = None
    out["AJ_SAMPLE"] = None
    out["AJ_SPEC"] = None
    try:
        out["DRAFT_FOLDER"] = aj_env.resolve_draft_folder()
    except BaseException as exc:          # 含 SystemExit（aj_env 找不到目录时会主动退出）
        aj_report.line("warn", value=f"draft-folder-unresolved={exc}")
    # 通道 B（清单 §3）：调用方预扫描的事实直接进脚本全局命名空间 —— **完全不经过模型上下文，零 token**。
    # 事实文件由调用方用 `aj_probe.py --facts` 写好（`AGENTS.md` 里只放 ≤2 KB 的摘要）。
    # ⛔ 本文件里读**一切 JSON**（事实 / 冻结 / 历史 / 落盘草稿）统一用 `utf-8-sig`：
    #    它对**无 BOM** 的文件与 `utf-8` **逐字节等价**（只在有 BOM 时剥掉前 3 字节），
    #    所以是严格更宽容的替换；而 AJ 自有 JSON 现在**就是带 BOM 的**（见 aj_probe.atomic_write_text）。
    facts_path = os.environ.get("AJ_FACTS", "")
    if facts_path and Path(facts_path).is_file():
        try:
            facts = _facts_json(facts_path)
            # ⭐ §23.101：注入前把**已经不在盘上**的关键帧路径剔掉（同一个 facts dict 是
            #    "要交给模型的那一份"；事实文件本身不动）。⛔ 死链路径一律不给。
            gone = aj_checks.prune_facts_frames(facts)
            # ⭐ next35：**没有"不许读图"这件事了** —— 本轮只按 `granted` 清单（≤20）裁剪注入副本。
            #    清单来源：冻结档里的 `granted`（`--grade` 已按"样片优先 + 素材轮转"算好）；
            #    没有冻结档/旧档没这个键 ⇒ 现场按同一套链算一遍（同源，⛔ 不做第二套）。
            #    ⛔ 只裁这份**注入副本**；事实文件本身不写（每个素材夹一份的长期数据）。
            _granted_paths = []
            try:
                _fz = aj_checks.load_freeze(aj_checks.grade_freeze_path(facts_path))
                # ⭐ 2026-11-06：`granted`（素材 20）＋ `granted_extra`（样片 ≤12）都算可读 ✓
                _granted_paths = aj_checks.freeze_grants(_fz)
            except Exception:                                     # noqa: BLE001
                _granted_paths = []
            if not _granted_paths:
                _smp = aj_checks.sample_opening_frames(facts)
                # ⭐ 2026-11-20：用户点名素材每段先发 2 张（与冻结档同一份点名表）
                _prio = []
                try:
                    _prio = aj_checks.named_materials(
                        str((aj_checks.intent_request(facts_path) or {}).get("text") or ""),
                        facts.get("materials") or [])
                except Exception:                             # noqa: BLE001
                    _prio = []
                _granted_paths = [str(f.get("path")) for f in aj_checks.granted_frames(
                    facts.get("materials") or [], limit=aj_checks.READ_FRAMES,
                    sample_frames=_smp, priority=_prio)]
            # ⭐ 2026-11-10 真机：冻结档可能早于样片分析 ⇒ 活事实里的样片帧也要进清单
            _granted_paths = aj_checks.union_sample_grants(_granted_paths, facts)
            # 死链一条都不注入（与 §23.101 同口径）；点播帧在 aj-frames-at 里，同样按可达性过滤
            _granted_paths = aj_checks.reachable_frames(_granted_paths)
            aj_checks.keep_only_granted(facts, _granted_paths)
            out["AJ_FACTS"] = facts
            out["AJ_BEATS"] = {m["name"]: (m.get("beats") or {}).get("onsets") or []
                               for m in facts.get("materials", [])
                               if (m.get("beats") or {}).get("onsets")}
            # ⭐ 2026-11-02 真机：模型用本机缓存歌当 BGM 时，素材夹网格没有它 ⇒ 检查失检。
            #    把缓存歌**也**并进 AJ_BEATS（键 `本机缓存BGM(文件名)`，值已是**秒**级 onset ✓）
            #    —— 模型照着排点即可；拍点检查会按草稿实际用的那首判（`_draft_beats` ✓）。
            _songs = _bgm_songs(facts_path)
            if _songs:
                out["AJ_BEATS"].update(
                    {k: v.get("onsets") or [] for k, v in _songs.items()})
            # ⭐ §23.116：样片手法画像（事实新键 `sample`）走**同一条零 token 通道** ⇒ 脚本里
            #    `AJ_SAMPLE` 直接可取（同款节奏/结构/转场占比/对齐率/记忆点位置/调性/文字层倾向）。
            #    ⚠️ 没有这个键 ⇒ 注入 `None`（**不是**空 dict）：`if AJ_SAMPLE:` 这种写法能正常判假，
            #    又不会给出一个"看起来有值"的空壳（本项目招牌失败模式见上面 DRAFT_FOLDER 那段）。
            _s = facts.get("sample")
            out["AJ_SAMPLE"] = _s if isinstance(_s, dict) and _s.get("rhythm") else None
            # ⭐ 2026-11-07（P2）：spec 走零 token 注入；读不出 ⇒ 注入 None（调用方另有门）。
            _spec_file = aj_checks.spec_path(facts_path)
            if _spec_file and Path(_spec_file).is_file():
                _spec_val, _spec_err = aj_checks.load_spec(_spec_file)
                if _spec_val is not None:
                    out["AJ_SPEC"] = _spec_val
                else:
                    aj_report.line("warn", value=f"spec-unreadable={_spec_err}")
            if gone:
                aj_report.line("warn", value=(
                    f"grade-frames-unreachable 事实里 {gone} 条关键帧路径现在不在盘上 ⇒ "
                    f"已从注入的 AJ_FACTS 里剔掉 ⇒ 画面类问题只能如实说看不到，⛔ 不许猜"))
        except Exception as exc:                              # noqa: BLE001
            # 事实是锦上添花：读不到就退化成"没有事实"，**绝不拖垮整次任务**
            aj_report.line("warn", value=f"facts-unreadable={exc}")

    def add_spec_layers(draft, spec=None, facts=None):
        """模板调用：`add_spec_layers(draft)`，默认读注入的 AJ_SPEC / AJ_FACTS。"""
        return _add_spec_layers(
            draft,
            out.get("AJ_SPEC") if spec is None else spec,
            out.get("AJ_FACTS") if facts is None else facts)

    out["add_spec_layers"] = add_spec_layers
    return out


def _track_summary(captured: list) -> str:
    """把捕获到的草稿**现有轨道**列成一行 —— 轨道名/类型报错时这是最有用的一条信息。

    实测（2026-10-16）：`draft.tracks` 是 **按轨道名做键的 dict**，轨道对象上
    属性名为 `name` / `track_type`（枚举，`.value` 得 `video`/`text`…）/ `segments`。
    """
    if not captured:
        return ""
    try:
        draft = captured[-1][2]                       # (folder, name, draft)
        parts = []
        for tr in (draft.tracks or {}).values():
            tt = getattr(tr, "track_type", None)
            # 实测：TrackType 的 `.name` 才是 'video'/'text'；`.value` 是重量级 TrackTypeMeta
            label = getattr(tt, "name", None) or getattr(tt, "value", None) or "?"
            parts.append(f"{getattr(tr, 'name', '?')}"
                         f"({label}, {len(getattr(tr, 'segments', []) or [])} 段)")
        return "、".join(parts) if parts else "（草稿里一个轨道都还没有）"
    except Exception:                                 # noqa: BLE001
        return ""


# ── §23.148：**运行计数**（观测用 ⛔ 不进任何判定 ✗）──────────────────────────────
# 为什么放在 `main()` 最开始：真机第二十一轮 5 次执行失败（枚举参数/字体名/变速）✗，
#   而计数只记到 **2** ✗ —— 因为 `_run_script` 在 `_grade` **之前**跑 ✓，脚本一抛异常
#   `_grade` 整段就不执行 ✗ ⇒ **失败的那些运行一个都没数上** ✗ 而它们正是最贵的 ✓。
#   ⇒ 计数必须在"任何可能失败的事"之前 ✓；`run=#N` 挂在失败路径（`script-exception` 那行）上 ✓。
_RUN_NO = 0
# ⭐ 2026-11-01：**本轮指纹**（`request_round_id|日期` 的前半）—— no-op 判定要区分
#   「同一轮里连跑」（该喊「本轮第 N 次」）与「上一轮跑过、这轮又跑出一模一样」（该说「和上一轮一样」）。
#   实测教训（本轮 T3）：`same` 是**跨轮累计**的，而警告当时被 `_RUN_NO >= 2` 卡住 ——
#   新的一轮第一次跑就 `same=2` ⇒ **一个字都没喊**（用户正是让它"原样再跑一遍"）。
_ROUND_ID = ""
# ⭐ 2026-11-01（§23.190）：本次运行的 no-op 累计次数（≥2 ⇒ 结果行带上 `noop=N`）。
#   为什么要抄一份到 result 行：模型会把输出管进 `Select-String` 只留 `result|check|preflight`，
#   `warn value=no-op` 被滤掉 ⇒ 它看不见"这次没改任何东西"，又白跑一次（真机实测 ✗）。
_LAST_NOOP = 0
# ── §3 工作 4（2026-11-02）：干跑模式 ────────────────────────────────────────
# `--dry`：runpy 全跑、checks 全跑，但 `ScriptFile.save()` 被改写到临时目录 ⇒
# 正式草稿目录不落 `draft_content.json`、不写 plan、不进失败计数（设计 §3「干跑模式」）。
# `_DRY_SAVED`：id(draft) → 临时 JSON 路径（落盘级检查改读这份）。
_DRY = False
_DRY_SAVED: "dict[int, str]" = {}
_DRY_DIR = ""


def _bump_run_no() -> int:
    """把这一代运行数 +1 并记进模块全局 ✓（失败静默 ⇒ 0，⛔ 绝不抛 ✗）。"""
    global _RUN_NO, _ROUND_ID
    _RUN_NO = 0
    _ROUND_ID = ""
    try:
        facts_path = os.environ.get("AJ_FACTS", "")
        if not facts_path:
            return 0
        freeze = aj_checks.load_freeze(aj_checks.grade_freeze_path(facts_path))
        _ROUND_ID = aj_checks.request_round_id(str((freeze or {}).get("request_host") or ""))
        key = "%s|%s" % (_ROUND_ID, aj_checks.today_stamp())
        _RUN_NO = int(aj_checks.bump_run_count(aj_checks.run_counts_path(facts_path), key) or 0)
    except Exception:                                       # noqa: BLE001
        _RUN_NO = 0
        _ROUND_ID = ""
    return _RUN_NO


def _facts_legacy_hint(facts_path: str) -> None:
    """旧事实（§23.111 之前写的）没有 `duration_s` ⇒ 一句话给出**可照抄**的补救路径。

    为什么值得一句话：`duration` 是**微秒**、`duration_s` 才是秒 ✓ 两个字段并排时模型一眼能对；
    只剩 `duration` 时它很容易把 13,800,000 当秒 ✗（§23.111 那几轮就是这么烧的）。
    ⛔ 不改事实、⛔ 不拦、⛔ 不影响 rc；事实齐全时**一个字都不说**。
    """
    mats = [m for m in _facts_materials(facts_path) if isinstance(m, dict)]
    media = [m for m in mats if str(m.get("kind") or "") in ("video", "audio")]
    missing = [m for m in media
               if not isinstance(m.get("duration_s"), (int, float)) and m.get("duration")]
    if not media or not missing:
        return
    aj_report.line("warn", value=(
        f"facts-legacy 有 {len(missing)}/{len(media)} 条音视频素材**缺 `duration_s`**（旧事实格式）⇒ "
        "秒数一律自己换算：`duration / 1e6`（`duration` 是**微秒**）"
        "；⛔ 别把微秒数当秒、⛔ 别去猜素材多长 —— 素材总时长以 `total_seconds` 为准"))


def _facts_material_names(limit: int = 12) -> str:
    """AJ_FACTS 里的素材名（一行展示用）。读不到/没有事实 ⇒ 空串（⛔ 不猜、⛔ 不报假数据）。"""
    try:
        facts_path = os.environ.get("AJ_FACTS", "")
        if not facts_path or not os.path.isfile(facts_path):
            return ""
        data = _facts_json(facts_path)
        names = [str(item.get("name") or "")
                 for item in (data.get("materials") or []) if isinstance(item, dict)]
        names = [n for n in names if n]
        if not names:
            return ""
        shown = "、".join(names[:limit])
        return f"本轮可用素材：{shown}" + (f"…（共 {len(names)} 个）" if len(names) > limit else "")
    except Exception:                                       # noqa: BLE001
        return ""


def _hint_script_exception(exc: BaseException, tracks: str = "") -> None:
    """把「模型自己能一眼改对」的报错变成一条精确 `[AJ] warn` —— 省掉一轮盲试。

    真机上反复白跑的两类（2026-10-16 各批都出现过）：
      ① 切片 end 超过素材时长 ⇒ `ValueError: 截取的素材时间范围 [start=…, end=…] 超出了素材时长(…)`
      ② 往不存在的轨道加片段 ⇒ `NameError: 不存在名为 '主轨道' 的轨道`
         （忘了 `append_track(TrackSpec(TrackType.video, "主轨道"))`，或名字没逐字一致）
      ③ 片段类型与轨道类型不符 ⇒ `TypeError: New segment (…) is not of the same type as the track (…)`

    这两类信息本来就在 `AGENTS.md`/`AJ_FACTS`/草稿里 ⇒ **不是信息缺失，是疏忽** ——
    所以这里只做「把已知事实摆到眼前 + 给出改法」，不做任何猜测、**不改 rc**。
    """
    msg = str(exc)

    # ②③ 轨道类：报错原文已实测
    m = re.search(r"不存在名为 '([^']+)' 的轨道", msg)
    if m:
        wanted = m.group(1)
        have = f"草稿现有轨道：{tracks}" if tracks else "草稿里目前还没有任何轨道"
        aj_report.line("warn", value=(
            f"track_not_found 你要往「{wanted}」加片段，但草稿里没有这个轨道 ⇒ {have} ⇒ "
            f"先 append_track(TrackSpec(TrackType.video, \"{wanted}\")) 再 add_segment；"
            f"轨道名必须与 TrackSpec 里**逐字一致**（全角/半角括号、空格都算不同）"))
        return
    # ⚠️ 实测原文(2026-10-16)：`不存在接受 '<class 'pyJianYingDraft.effect_segment.EffectSegment'>' 的轨道`
    #    —— 我第一版按会话摘要写成了 `不存在接受 (\w+) 的轨道` ⇒ 永远匹配不上（原文里是 <class '…'>）
    m = (re.search(r"不存在接受\s*'?<class '([\w.]+)'", msg)
         or re.search(r"不存在接受\s*'?([A-Za-z_][\w.]*)", msg))
    if m:
        seg_cls = m.group(1).split(".")[-1]
        ttype, tname = {
            "EffectSegment": ("effect", "特效轨道"),
            "FilterSegment": ("filter", "滤镜轨道"),
            "TextSegment": ("text", "文字轨"),
            "AudioSegment": ("audio", "音频轨"),
            "VideoSegment": ("video", "主轨道"),
        }.get(seg_cls, ("effect", "对应类型轨道"))
        have = f"草稿现有轨道：{tracks}" if tracks else "草稿里目前还没有任何轨道"
        aj_report.line("warn", value=(
            f"track_not_found 草稿里没有能放「{seg_cls}」的轨道 ⇒ {have} ⇒ "
            f"挂在 draft 上的独立轨道用法**必须先建轨道**："
            f"append_track(TrackSpec(TrackType.{ttype}, \"{tname}\")) —— "
            f"片段级的 seg.add_effect/add_filter/add_animation 才不需要建轨道"))
        return
    if "is not of the same type as the track" in msg:
        seg = re.search(r"New segment \(<class '([\w.]+)'>\)", msg)
        trk = re.search(r"the track \(<class '([\w.]+)'>\)", msg)
        aj_report.line("warn", value=(
            f"track_wrong_type 片段类型({(seg.group(1).split('.')[-1] if seg else '?')}) "
            f"与轨道类型({(trk.group(1).split('.')[-1] if trk else '?')})不匹配 ⇒ "
            f"画面片段只能加到 video 轨道、文字加到 text 轨道、音频加到 audio 轨道；"
            f"{('草稿现有轨道：' + tracks) if tracks else ''}"))
        return
    # ⭐ 2026-11-01 真机（口播轮 step 40）：把带视频轨的 .mp4 塞给 `AudioMaterial` ⇒ 库拒绝，
    #    但报错只说了"不许"，没说"那该怎么办" ⇒ 模型又花 7 步去翻 aj_env 找 ffmpeg ✗。
    if "音频素材不应包含视频轨道" in msg:
        aj_report.line("warn", value=(
            "audio_material_has_video 你要当**音频**用的文件里带视频轨 ⇒ 库拒绝把它建成 AudioMaterial ✗ ⇒ "
            "要么先抽出音轨（本机 ffmpeg 用现成注册表定位，⛔ 别猜路径）：\n"
            "  import subprocess; from aj_env import find_jianying_ffmpeg\n"
            "  exe, _ = find_jianying_ffmpeg(); wav = os.path.join(os.environ[\"AJ_TMP\"], \"voice.wav\")\n"
            "  subprocess.run([exe, \"-y\", \"-i\", src, \"-vn\", \"-ac\", \"1\", \"-ar\", \"44100\", wav], check=True)\n"
            "  然后 AudioMaterial(wav)（`sys.path` 里要能 import aj_env：`sys.path.insert(0, \"<本 Skill 的 scripts 目录>\")` ✓）；\n"
            "要么这段画面对着镜头本身 ⇒ 直接用 VideoSegment(源, …) 入 video 轨（它自带原声），⛔ 不必再建 AudioSegment"))
        return
    # ⭐ 2026-11-01 真机（口播轮 step 31）：同一轮里把 `append_track(TrackSpec(..., "样片"))` 写了两遍
    #    （循环里建轨）⇒ NameError，只报"已存在"不给替代写法 ⇒ 又白跑一轮 ✗。
    m = re.search(r"名为 '([^']+)' 的轨道已存在", msg)
    if m:
        name = m.group(1)
        aj_report.line("warn", value=(
            f"track_duplicate 草稿里已经有叫「{name}」的轨道 ⇒ **不要再 append_track 一次** ✗；"
            f"直接 `draft.add_segment(seg, \"{name}\")` 挂进去 ✓"
            f"（轨道**只建一次**：把 `trk = draft.append_track(TrackSpec(...))` 挪到循环外面，"
            f"或者只留第一次、后面都用 add_segment 的那个字符串名；"
            f"{('草稿现有轨道：' + tracks) if tracks else ''}）"))
        return

    # ④ ⭐ §23.149（第二十一轮真机 ✗）：**枚举名 / 参数名认不出**占了那一轮 5 次失败里的 3 次 ✗
    #    （「fix effect params」「speed fallback」「fix font name」各白跑一枪 ✓）
    #    库里这三种错各有稳定的原文（`effect_meta.py` 实测）⇒ 直接把"该怎么查"摆到眼前 ✓
    #    ⛔ 不改 rc ✗、⛔ 不猜正确名字 ✗（名字在 `enums-quickref.md` / `from_name` 里 ✓）。
    m = re.search(r"Effect named '([^']+)' not found", msg)
    if m:
        aj_report.line("warn", value=(
            f"enum_name_not_found 素材库里没有叫「{m.group(1)}」的特效/滤镜 ✗ ⇒ "
            f"**按中文名查**：`VideoSceneEffectType.from_name(\"中文名\")` ✓"
            f"（`TransitionType` / `VideoSceneEffectType` / `TextStyle` 这些子类都有这个静态方法 ✓ "
            f"⚠️ 实测它内部会**转小写**再比 ⇒ 中文名照抄即可 ✓）；"
            f"名字清单在 `references/enums-quickref.md` ✓ ⛔ 别猜英文拼写 ✗、⛔ 别去遍历 123 个成员 ✗"))
        return
    # ⚠️ 第二十一轮真机："fix font name"那一枪的真实报错形态（实测：枚举上一句 `AttributeError: 闪白不存在`）
    m = re.search(r"type object '(\w+)' has no attribute '(\w+)'", msg)
    if m:
        aj_report.line("warn", value=(
            f"enum_member_unknown `{m.group(1)}.{m.group(2)}` 不存在 ✗ ⇒ 这个枚举的成员名是**中文大写名**，"
            f"而且名字以 `references/enums-quickref.md` 为准 ✓；"
            f"更稳的写法是按中文名查：`{m.group(1)}.from_name(\"...\")` ✓（认不出会明说 not found ✓）"))
        return
    m = re.search(r"Invalid parameter value\s+([\d.eE+-]+)\s+within\s+(\S+)", msg)
    if m:
        aj_report.line("warn", value=(
            f"effect_param_invalid 特效参数 `{m.group(1)}` 不在允许范围 `{m.group(2)}` 里 ✗ ⇒ "
            f"**把这个参数删掉走默认值** ✓（签名里带默认值的都别硬填 ✓）；"
            f"要么按 `api-quickref` 里那个特效的 `params` 说明给合法值 ✓"))
        return
    m = re.search(r"got an unexpected keyword argument '([^']+)'", msg)
    if m:
        aj_report.line("warn", value=(
            f"api_kwarg_unknown 这个函数/类没有 `{m.group(1)}` 这个关键字参数 ✗ ⇒ "
            f"**名字以 `api-quickref` 的机器读数为准** ✓（那份文件的签名是真从库里 dump 的 ✓）；"
            f"⛔ 别试第三个拼法 ✗ —— 直接 `grep` 那份文件里这个类名 ✓"))
        return

    # ⑤ ⭐ §23.147（第十七轮真机 ✗）：**相邻片段重叠**（模型靠 2 次失败才修好 ✗）
    #    真机 trace：执行器跑 3 次，前两次 FAIL，最后一次的说明是「fixed segment order」✓
    #    ⇒ 典型成因是"上一段终点 / 下一段起点"差了 1µs（`tim("13.978s")` 按端点取整 ✗）
    #      或按浮点秒连加 ✓。库的原文（`pyJianYingDraft/track.py:174` 实测）是
    #      `New segment overlaps with existing segment [start: …, end: …]`（**微秒** ✓）
    #      ⇒ 直接把"上一段占到哪儿"换算成秒摆给它 ✓ 让它一次改对 ✓（省一轮 ✓）。
    m = re.search(r"overlaps with existing segment\s*\[start:\s*(\d+),\s*end:\s*(\d+)\]", msg)
    if m:
        a_us, b_us = int(m.group(1)), int(m.group(2))
        aj_report.line("warn", value=(
            f"segment_overlap 你要加的这段与轨道上已有的 "
            f"[{a_us / 1e6:.3f}s, {b_us / 1e6:.3f}s) 重叠 ⇒ **二选一**："
            f"把后一段起点抬到 **≥ {b_us}**（整数微秒 ✓ 直接拿上一段终点那个数用 ✓），"
            f"或把**前一段缩短/往后挪**（⛔ 同一时刻只能有一段）✓；"
            f"⛔ 别写 `tim(\"{b_us / 1e6:.3f}s\")` —— 它按端点取整会再差 1µs ✓ 又撞一次 ✗；"
            f"⛔ 也别在浮点秒上连加：先 `int(round(t * 1_000_000))` 再算 ✓"))
        return

    # ⭐ 2026-11-01 真机（口播轮 step 18）：模型自己编了个素材名 `story.mp4` ⇒ FileNotFoundError，
    #    只报"找不到"不说"有哪些" ⇒ 它得再花一轮去列目录/查事实 ✗。事实就在 AJ_FACTS 里。
    m = re.search(
        r"找不到\s*([A-Za-z]:[\\/][^\r\n\"']+?\.(?:mp4|mov|mkv|avi|webm|flv|wmv|mp3|wav|m4a|aac|flac|ogg|jpg|jpeg|png|webp|gif))(?![A-Za-z0-9])",
        msg, re.I)
    if m:
        missing = m.group(1).strip()
        have = _facts_material_names()
        aj_report.line("warn", value=(
            f"material_missing 这个文件不存在：{missing} ⇒ 脚本里的素材路径**照抄 AJ_FACTS**（`materials[].path`），"
            f"⛔ 别按名字自己拼、⛔ 别猜目录；{have + ' ⇒ ' if have else ''}"
            f"先确认文件存在再构造 VideoMaterial/AudioMaterial（假路径必抛 FileNotFoundError）"))
        return

    # ① 切片超时长
    m = re.search(r"截取的素材时间范围\s*\[start=(\d+),\s*end=(\d+)\]\s*超出了素材时长\((\d+)\)",
                  msg)
    if not m:
        return
    start, end, dur = (int(x) for x in m.groups())
    dur_s = dur / 1e6
    hi = f"{dur_s:.2f}s"
    # ── ⭐ §23.111 单位诊断（真机实测，§23.110）：**把微秒当秒**是最常见的那一种错 ✗ ────────
    # 现场：`aj-facts.json` 里 `duration` 是**微秒**（`test.mp4` = 13,700,000 µs = 13.7 s），
    #   模型按秒用它 ⇒ 写成 `trange("2500000s", …)`（它本意是 2.5 s 的**微秒数**）⇒ 抛本异常。
    #   ⛔ 旧文案是**反向教错**：它把 `start/1e6` 原样回显进建议里 —— 实测原文
    #   「要整段就用 `trange("2500000.00s","5.00s")`」✗ ⇒ 模型照着改，**错得更深**。
    # 判据（两条同时成立才算"微秒当秒"，⛔ 不误报"真的写了超长秒数"那一种）：
    #   ① 报错里的 start 换算成秒以后**大得离谱**（> max(素材时长×4, 60s)：跨越量级）；
    #   ② 把"它写的那个数"当**微秒**读，落在素材内部且 ≥0.05s（⇒ 那才是它的本意，不是灰尘级数值）。
    #   ⚠️ 反例（必须**不**判成单位错，回归用例 U 守着）：素材 1.7s 却故意写 99s ⇒ 99e6 µs/1e12
    #     = 9.9e-5 s（灰尘级）⇒ 走老文案 ✓。
    # 纪律：⛔ 建议里**只许出现正确的数**（本意秒数 / 0.00s / 素材时长），⛔ 绝不把错数字写进建议。
    asked_s = start / 1e6                     # 报错里的微秒数换成的"秒"（= 它写的那个数）
    end_s = end / 1e6
    as_us_s = start / 1e12                    # 把"它写的那个数"当微秒读 ⇒ 它本意的秒数
    if asked_s > max(dur_s * 4, 60.0) and 0.05 <= as_us_s <= dur_s:
        aj_report.line("warn", value=(
            f"material_too_short ⛔ 这数看着是**把微秒当秒**：你写的 {asked_s:.0f} 其实是 "
            f"{asked_s:.0f} 微秒 = **{as_us_s:.2f} 秒** ⇒ 该写 \"{as_us_s:.2f}s\"。"
            f"这个素材只有 {hi} ⇒ 要整段就写 trange(\"0s\", \"{hi}\")，"
            f"要从那一点起就写 trange(\"{as_us_s:.2f}s\", \"{hi}\")；"
            f"⛔ 别把微秒数当秒（`duration` 是**微秒**、同伴 `duration_s` 才是**秒**）"))
        return
    # ⭐ 2026-10-31 真机（v11 那轮连撞 2 次）：旧文案有两处**反向教错** ——
    #   ① 把 `end`（终点时刻）当"这一段多长"写进括号：1.70s→2.70s 其实只有 1.00s 长 ✗；
    #   ② 起点恰好等于素材末尾时给 `trange("1.70s","1.70s")` —— 那是 **0 长片段**，
    #      照着改会静默废掉一段（零长片段是执行器**硬失败**的原因之一）✗。
    #   ⇒ 分成"已经到底"与"剩余不够"两种说法，且只给**能用的数**。
    remain = max(0.0, dur_s - min(asked_s, dur_s))
    if asked_s >= dur_s - 0.02:
        aj_report.line("warn", value=(
            f"material_too_short 你从 {asked_s:.2f}s 起切，但这个素材只有 {hi} ⇒ **已经到底（剩 0.00s）**；"
            f"这一段要换素材，或把起点挪到 ≤ {max(0.0, dur_s - 0.20):.2f}s "
            f"（⛔ 别把起点写成 {hi} —— 那会得到 **0 长片段**，执行器照样判空 ✗）"))
        return
    want_s = end_s - asked_s
    if want_s > remain + 0.02:
        aj_report.line("warn", value=(
            f"material_too_short 这段要 {want_s:.2f}s（{asked_s:.2f}s→{end_s:.2f}s），"
            f"但这个素材只有 {hi}、从 {asked_s:.2f}s 起只剩 {remain:.2f}s ⇒ 把这段压到 ≤ {remain:.2f}s，"
            f"或改用别的素材 / 同一段重复拼接 ＋ 变速（一个素材切不出比自己更长的连续画面；"
            f"每个素材的真实时长在 AJ_FACTS 里逐个都有）"))
        return
    aj_report.line("warn", value=(
        f"material_too_short 你要切 {asked_s:.2f}s~{end_s:.2f}s（{want_s:.2f}s 长），但这个素材只有 {hi} ⇒ "
        f"要整段就用 trange(\"{asked_s:.2f}s\",\"{hi}\")；每个素材的真实时长在 AJ_FACTS 里逐个都有"
        f"（`duration`=微秒、`duration_s`=秒）"))


AJ_MARK_NAME = ".aj-generated.json"     # 我们生成的草稿的归属标记（§23.107）
AJ_MARK_FRESH_S = 3600                  # 标记多久之内算"本次任务的中间版本"
AJ_MARK_SLACK_S = 2.0                   # "我们写完之后没人再存过"的容差


def _current_session_id() -> str:
    """当前会话 id（事实在 `aj-sessions/<id>/` 里时 = 目录名）；非会话运行 ⇒ 空串。

    ⛔ 为什么"归属"必须带会话：两个会话可以对同一素材夹并行、可能都叫同一个草稿名；
    只看"是 AJ 生成的 + 够新"就会把**另一个会话刚出的片**当自己的中间版本删掉。
    """
    try:
        state, shared = aj_env.split_facts_home(os.environ.get("AJ_FACTS", ""))
        if str(state) and state != shared:
            return state.name
    except Exception:                                   # noqa: BLE001
        pass
    return ""


def _mark_generated(draft_dir: Path) -> None:
    """给**我们生成的**草稿打归属标记（§23.107 里"中间版本可被安全替换"的唯一前提）。

    只写一个小文件，⛔ 绝不改草稿本身；失败只 warn 一行（更不能拖垮一次任务）。
    ⚠️ 草稿目录里多一个 `.` 前缀的小文件是安全的：真机草稿目录里本来就有加密驱动留下的
       `draft_content.json.IPGSD` / `aj-facts.json.IPGSD` 这类附加文件。
    """
    try:
        draft_dir.mkdir(parents=True, exist_ok=True)
        (draft_dir / AJ_MARK_NAME).write_text(
            json.dumps({"by": "auto-jianying-desktop", "at": int(time.time() * 1000),
                        "name": draft_dir.name, "session": _current_session_id()},
                       ensure_ascii=False),
            encoding="utf-8")
    except Exception as exc:                            # noqa: BLE001
        aj_report.line("warn", value=f"draft-mark-skipped={type(exc).__name__}")


def _replace_own_intermediate(target: Path) -> bool:
    """同名草稿是**我们自己刚生成的中间版本** ⇒ 可以安全替换（§23.107）。

    真机教训（2026-10-23，13.5 分钟那次）：一次任务在同一名字上连落 **v4…v18** ✗ ——
    §23.57 的"每次调整都建新草稿"确实让剪映立刻可见 ✓，但**中间版本全都留在用户草稿夹里** ✗，
    而且每轮都发一条 `draft-renamed`（实测 15 轮里 8 轮）⇒ 噪音 + 污染。

    ⛔ 只有**同时**满足以下全部条件才返回 True（任何一条拿不准 = False，**绝不删**）：
      ① 目录里有我们写的标记（⇒ 是 AJ 生成的，不是用户手做的草稿）；
      ② 标记**很新**（⇒ 是本次任务的中间版本，不是几天前的成品）；
      ③ `draft_content.json` 不比标记更新（⇒ 写完之后**没有人再存过它**；用户在剪映里
         打开并保存过，mtime 就会变新 ⇒ 那已经不算"我们的中间版本"了）；
      ④ **同一个会话**（会话级运行时的额外条件）：标记里的 `session` 必须等于当前会话。
         两个会话可以对同一素材夹并行、可能都叫同一个草稿名 —— 少了这一条，B 会把 A
         刚出的片当成"自己的中间版本"删掉。非会话运行（手工/回归）不看这一条。
    """
    try:
        mark = target / AJ_MARK_NAME
        if not mark.is_file():
            return False
        info = json.loads(mark.read_text(encoding="utf-8-sig"))
        if not isinstance(info, dict) or info.get("by") != "auto-jianying-desktop":
            return False
        sid = _current_session_id()
        if sid and str(info.get("session") or "") != sid:
            return False
        mt = mark.stat().st_mtime
        if (time.time() - mt) > AJ_MARK_FRESH_S:
            return False
        content = target / "draft_content.json"
        if content.is_file() and content.stat().st_mtime > mt + AJ_MARK_SLACK_S:
            return False
        return True
    except Exception:                                   # noqa: BLE001
        return False


def _fresh_own_sibling(root, name):
    """基名被**别人的**草稿占着时，找回**我们自己**在本次任务里落下的 `名字_vN`（§23.108）。

    真机事故（2026-10-23 14:52 那次）：基名 `快闪卡点混剪` 被一个 **11:37 由更早版本生成、
    当时还没有标记机制**的草稿占着 ⇒ `_replace_own_intermediate(基名)` 看不到标记 ⇒ 判"不是我们的"
    ⇒ 走改名分支落成 `_v2`；下一轮**又**只看到"基名没标记" ⇒ 再落 `_v3`…**一路涨到 `_v25`** ✗。
    实测：一轮任务里 9 条 `draft-renamed`、`draft-refreshed` **0 条** ⇒ §23.107 的治理在真机上等于没生效。

    ⇒ 补这一条：改名分支里先扫同前缀 `名字_vN`，挑**我们自己且够新**的那个（编号最大者）**替换掉**，
    名字从此稳定在 `名字_vN` 上、不再继续膨胀 ✓。⛔ 那个占着基名的草稿**一个字都不动** ✗。
    """
    try:
        best = None
        for cand in Path(root).iterdir():
            if not cand.is_dir():
                continue
            m = re.fullmatch(r"(.+)_v(\d+)", cand.name)
            if not m or m.group(1) != name:
                continue
            if not _replace_own_intermediate(cand):
                continue                        # 不是我们的 / 不新鲜 / 用户存过 ⇒ 绝不碰
            n = int(m.group(2))
            if best is None or n > best[0]:
                best = (n, cand)
        return best[1] if best else None
    except Exception:                           # noqa: BLE001
        return None


def _version_draft_name(self, args, kw):
    """同名草稿已存在 ⇒ ① 是**我们刚生成的中间版本**就**直接替换**（§23.107，名字保持稳定）；
    ② 否则自动改名成 `名字_v2` / `_v3`…（§23.57，⛔ 用户自己的草稿只改名、绝不删）。
    ③ 改名分支里若已有**我们自己**的 `名字_vN`（§23.108）⇒ 替换它而非再造一个更新的编号。

    返回 `(args, kw, renamed_or_None)`：改过名就把新名字同步进 args[0] / kw["draft_name"]，
    并给模型一条**看得懂**的说明（执行器输出里那一行，模型下一步就读到了）。
    """
    try:
        name = args[0] if args else kw.get("draft_name")
        if not isinstance(name, str) or not name.strip():
            return args, kw, None                      # 名字不是字符串 ⇒ 交给原函数报错
        root = str(getattr(self, "folder_path", "") or "") or aj_env.draft_folder_or_empty()
        if not root:
            return args, kw, None                      # 目录都解析不出来 ⇒ 不插手
        target = Path(root) / name
        if not target.exists():
            return args, kw, None                      # 全新草稿 ⇒ 什么都不做（最常见路径）
        # ① 自己的中间版本 ⇒ 直接替换（名字不变 ⇒ 剪映里始终只有**一个**成品）
        # ⛔ 干跑是排练 ⇒ **绝不删/替换任何既有草稿**（替换 = 毁掉正式版本 ✗），
        #    一律落到"新名字"分支（空壳由 `_dry_cleanup` 收走 ✓）。
        if not _DRY and _replace_own_intermediate(target):
            shutil.rmtree(target)
            aj_report.line(
                "warn",
                value=(
                    f"draft-refreshed 同名草稿「{name}」是**本次任务前几轮**由 AJ 生成的中间版本 ⇒ "
                    "已直接替换掉（草稿名保持稳定，不再攒 `_vN`）。⚠️ 本条不需要你做任何事："
                    "继续写同一个名字即可。"
                ),
            )
            return args, kw, None
        # ② 别人的草稿（用户手做的 / 旧的）⇒ 只改名，⛔ 绝不删
        #    ⭐ §23.108：但如果改名分支里**已经有我们自己**的 `名字_vN`（上一轮落下的）⇒
        #    替换它、名字稳定在 `名字_vN` 上；⛔ 绝不因为"基名被占"就一轮一个新编号涨下去。
        # ⛔ 干跑不替换（同上）⇒ 直接走 ③ 的新名字分支。
        own = (None if _DRY else _fresh_own_sibling(root, name))
        if own is not None:
            shutil.rmtree(own)
            aj_report.line(
                "warn",
                value=(
                    f"draft-refreshed 基名「{name}」被一个**不是本次任务生成的**草稿占着 ⇒ "
                    f"本次任务自己的中间版本「{own.name}」已直接替换（名字从此稳定，不再一路 `_vN` 涨下去）。"
                    "⚠️ 本条不需要你做任何事：继续写同一个名字即可；"
                    "⛔ 那个占着基名的草稿我一个字都不会动。"
                ),
            )
            if args:
                return (own.name,) + tuple(args[1:]), kw, own.name
            new_kw = dict(kw)
            new_kw["draft_name"] = own.name
            return args, new_kw, own.name
        # 挑一个没用过的编号：名字_v2 → _v3 → …
        n = 2
        while True:
            candidate = f"{name}_v{n}"
            if not (Path(root) / candidate).exists():
                break
            n += 1
        new_args = (candidate,) + tuple(args[1:]) if args else args
        new_kw = dict(kw)
        if not args:
            new_kw["draft_name"] = candidate
        aj_report.line(
            "warn",
            value=(
                f"draft-renamed 你请求的草稿名「{name}」已存在（且**不是**本次任务的中间版本）⇒ "
                f"本次实际写入「{candidate}」"
                "（剪映不会识别对已有草稿的改动，必须重启剪映才看得到；新建草稿则**立刻**可见。"
                "这是执行器自动做的，你不用改脚本，也不用记这条规矩）"
            ),
        )
        return new_args, new_kw, candidate
    except Exception as exc:                            # noqa: BLE001
        # 改名只是体验优化：绝不能因为它拖垮一次任务
        aj_report.line("warn", value=f"draft-rename-skipped={type(exc).__name__}")
        return args, kw, None


def _patch_tim_guard() -> None:
    """调用方侧猴子补丁：`tim()` 遇到**没带单位字母的时长字符串**时**响亮告警**（§23.63）。

    ⛔ 实测（2026-10-19，本机）：
      `tim('800')`  ⇒ **静默返回 0** ✗（会做出**零长度片段** ⇒ 那段画面直接消失，而脚本不报错）
      `tim('800ms')` ⇒ ValueError（这个够响 ✓）
      `tim('1.5s')` ⇒ 1500000 ✓、`tim(800)` ⇒ 800（int 直通 ✓）
    ⇒ 静默返 0 是**最坏的一种失败**：模型以为切了 0.8 秒，实际切了 0 秒，然后被
    `assert_no_empty_segments` 判失败 —— 但那条报错**不会告诉它根因是"少写了单位字母"**
    ⇒ 模型要靠猜，白烧调用（正是 D8 要消灭的错归因）。

    **只告警，绝不改行为**（返回值原样透传）：改行为风险太大，而"把病因说出来"已经足够。
    只对**字符串**且"只含数字/小数点、一个单位字母都没有"的输入告警 ⇒ 库内部拿 int/float 调用时
    **零误报**（已实测：三种正常写法都不触发）。
    """
    try:
        from pyJianYingDraft import time_util

        original = time_util.tim
        if getattr(original, "_aj_tim_guarded", False):
            return

        import re as _re

        def _wrapped(value, *args, **kw):
            # 判据用**行为**而非**字面**：先让原函数跑，再按结果分类。
            # ⛔ 教训（我第一版写错、被自己的测试抓住）：按"字符串里有没有 h/m/s 字母"判断，
            # `"800ms"` 里的 `m` 恰好是"合法字母" ⇒ **漏报**。行为判据没有这个洞，也不会误报
            # （合法的 `"0s"` 返回 0，但"非零数字"判据把它排除掉了）。
            raised = None
            result = None
            try:
                result = original(value, *args, **kw)
            except Exception as exc:                                # noqa: BLE001
                raised = exc
            try:
                if isinstance(value, str) and value.strip():
                    stripped = value.strip()
                    has_nonzero_digit = any(ch.isdigit() and ch != "0" for ch in stripped)
                    # 「返 0 且看着不像合法的零」= 静默失败。合法零只有 `0` / `0s` / `0.0s` 这类
                    # ⇒ 所以「含非零数字」或「一个数字都没有」都算可疑（后者能抓住 `tim('abc')`）。
                    looks_like_real_zero = not has_nonzero_digit and any(ch.isdigit() for ch in stripped)
                    if raised is not None:
                        aj_report.line(
                            "warn",
                            value=(
                                f"tim-unknown-unit `tim({stripped!r})` **解析失败**（{type(raised).__name__}）——"
                                "多半是单位写错了：`tim()` 只认 h / m / s 字母，**毫秒要写成小数秒**"
                                "（`\"0.8s\"` 而不是 `\"800ms\"`）。"
                            ),
                        )
                    elif result == 0 and not looks_like_real_zero:
                        aj_report.line(
                            "warn",
                            value=(
                                f"tim-bare-number `tim({stripped!r})` **静默返回 0** ⇒ 会做出零长度片段、"
                                "那段画面直接消失（脚本不会报错）。修法：**写单位字母**，例如 "
                                f"`tim(\"{stripped}s\")`（只认 h / m / s）。"
                            ),
                        )
            except Exception:                                       # noqa: BLE001
                pass                                                    # 告警绝不能拖垮任务
            if raised is not None:
                raise raised                                            # 行为原样透传
            return result

        _wrapped._aj_tim_guarded = True                             # type: ignore[attr-defined]
        time_util.tim = _wrapped                                    # type: ignore[assignment]
        # 包入口上的 `tim` 是对同一函数的重新导出 ⇒ 也要换掉，否则 `from pyJianYingDraft import tim` 拿不到守卫
        try:
            import pyJianYingDraft

            if getattr(pyJianYingDraft, "tim", None) is original:
                pyJianYingDraft.tim = _wrapped                      # type: ignore[assignment]
        except Exception:                                           # noqa: BLE001
            pass
    except Exception as exc:                                        # noqa: BLE001
        aj_report.line("warn", value=f"tim-guard-unavailable={type(exc).__name__}")


def _patch_register_speed_refs() -> None:
    """调用方侧猴子补丁：把文字 / 贴纸片段的 **speed 素材**补登记进 `materials.speeds`（§23.62）。

    ⛔ 缺陷（2026-10-19 真机 + 运行时内省双向确认）：
      `segment.py` 的 `MediaSegment.__init__` **无条件**写
        `self.extra_material_refs = [self.speed.global_id]`
      而 `_script_file_segments.py` 里只有 **VideoSegment / AudioSegment** 分支会把
      `segment.speed` 追加进 `self.materials.speeds`；**TextSegment / StickerSegment 分支不登记**。
      ⇒ 每个文字片段、每个贴纸片段各留 **1 个悬空引用** ⇒ AJ 自己的 `assert_no_dangling` **报 FAIL、
      runner 退出码 1** ⇒ 模型去"修"一个**根本不是它写错**的问题（正是 D8 要消灭的错归因）。

    实测（内省）：视频段 ⇒ `speeds` 涨 1 且 ref 能解析 ✓；文字段 / 贴纸段 ⇒ `speeds` 不变、ref 悬空 ✗。
    真草稿侧：被剪映打开保存过的草稿里，文字段的 ref **确实**解析到 `speeds` 槽位（剪映自己会补）
    ⇒ 本补丁**复现真草稿的既有形态，不是发明新形态**。

    判断方式**不看片段类型，只看事实**：`add_segment` 之后扫新片段的 `extra_material_refs`，
    凡是"既没在任何素材槽位登记、又正好等于该片段 `speed.global_id`"的，就把 `speed` 登记进
    `materials.speeds`。将来库再出同构缺陷也能一并兜住。
    """
    try:
        from pyJianYingDraft.script_file import ScriptFile

        original = ScriptFile.add_segment
        if getattr(original, "_aj_speed_refs_patched", False):
            return

        def _segment_refs(seg) -> "list[str]":
            out = []
            try:
                for ref in getattr(seg, "extra_material_refs", None) or []:
                    if isinstance(ref, str) and ref:
                        out.append(ref)
            except Exception:                                       # noqa: BLE001
                pass
            return out

        def _known_ids(materials) -> "set[str]":
            """草稿里**已登记**的全部素材 id（自省收集，避免枚举漏槽位）。"""
            ids = set()
            try:
                for value in vars(materials).values():
                    if isinstance(value, list):
                        for item in value:
                            gid = getattr(item, "global_id", None)
                            if isinstance(gid, str) and gid:
                                ids.add(gid)
                            elif isinstance(item, dict) and isinstance(item.get("id"), str):
                                ids.add(item["id"])
            except Exception:                                       # noqa: BLE001
                pass
            return ids

        def _wrapped(self, *args, **kw):
            global _SPEED_REF_FIXED
            result = original(self, *args, **kw)
            try:
                seg = args[0] if args else kw.get("segment")
                speed = getattr(seg, "speed", None)
                speed_id = getattr(speed, "global_id", None)
                mats = getattr(self, "materials", None)
                if (
                    speed is not None
                    and isinstance(speed_id, str)
                    and speed_id
                    and mats is not None
                    and speed_id in _segment_refs(seg)
                    and speed_id not in _known_ids(mats)
                ):
                    bucket = getattr(mats, "speeds", None)
                    if isinstance(bucket, list):
                        bucket.append(speed)
                        _SPEED_REF_FIXED += 1
                        if _SPEED_REF_FIXED > 1:                    # 长文只打一次（见模块头注释）
                            return result
                        aj_report.line(
                            "warn",
                            value=(
                                "fixed-dangling-speed 片段（文字/贴纸）的 speed 素材已自动补登记进 materials.speeds"
                                " ⇒ 本类不用改 spec；⚠️ 若 dangling 非 ok，那些是转场/滤镜/动画等**另一批**引用"
                                " ⇒ 照 detail 改，别拿本行当免修理由。"
                                # ⭐ §23.105 A1（2026-10-23）：真机 16 分钟取证的头号浪费源就是**这里缺一句限定** ——
                                #    同一轮里既出现本行「不用为此改 spec」，又出现 `dangling` 检查非 ok，
                                #    模型读成「说不用改、可检查还是红」⇒ 去改一个**根本不是同一批**的东西（踩过）。
                                #    两者语义上确实是**不同批次**的引用（本条已补登记 ⇒ 不会再出现在悬空项里），
                                #    但输出里没有任何话点明这一点。⛔ 只补措辞：`assert_no_dangling` 的判定一个字不放宽。
                                #    2026-11-27：整段压成一行（真机一轮 3 次 build = 18 行噪音），语义不变。
                            ),
                        )
            except Exception as exc:                                # noqa: BLE001
                aj_report.line("warn", value=f"speed-ref-patch-skipped={type(exc).__name__}")
            return result

        _wrapped._aj_speed_refs_patched = True                      # type: ignore[attr-defined]
        ScriptFile.add_segment = _wrapped                           # type: ignore[assignment]
    except Exception as exc:                                        # noqa: BLE001
        # 补丁失败绝不能挡住一次任务（最坏 = 保持旧行为：文字/贴纸报悬空引用）
        aj_report.line("warn", value=f"speed-ref-patch-unavailable={type(exc).__name__}")


def _flush_speed_ref_count() -> None:
    """轮末补一行计数（长文已只打一次）：本轮补登记了多少处 speed 悬空引用。"""
    if _SPEED_REF_FIXED > 1:
        aj_report.line("warn", value=(
            f"fixed-dangling-speed-count 本轮共自动补登记 {_SPEED_REF_FIXED} 处"
            "（上面那条说明只打一次）⇒ 仍然不需要为此改 spec"))


def _preflight_known_classes() -> dict:
    """预检用到的「类名 → 允许的关键字参数集」——**运行时从库本身取**，⛔ 不写死一份会漂移的表。"""
    import inspect
    import pyJianYingDraft as lib
    wanted = ("VideoSegment", "AudioSegment", "TextSegment", "StickerSegment",
              "VideoEffectSegment", "FilterSegment", "TextBubble", "TextStyle",
              "ClipSettings", "DraftFolder", "ScriptFile", "TrackSpec")
    out = {}
    for name in wanted:
        cls = getattr(lib, name, None)
        if cls is None:
            continue
        try:
            params = inspect.signature(cls.__init__).parameters
        except (TypeError, ValueError):
            continue
        out[name] = {k for k in params if k not in ("self", "args", "kwargs")}
    return out


def _preflight_segment_order(tree) -> "list[str]":
    """⑨ 片段级素材**挂晚了** —— `seg.add_transition(...)` 写在 `add_segment(seg, …)` 之后。

    为什么（2026-10-31 真机，同一轮撞 **2 次**）：`assert_no_dangling` 报
    「片段引用了转场素材 ⇒ 最可能的原因：add_transition 在 add_segment 之后才挂」——
    这**在跑之前就能看出来**（源码顺序），而每次失败 = 一次完整渲染 ＋ 一轮往返。
    ⛔ 只认"同一个块里、同一个变量、先 add_segment 后挂素材"这种**最确定的写法**；
      不同变量 / 跨块 / 列表下标 ⇒ 一律不看（模型可能用了别的正确姿势）。
    """
    import ast as _ast
    late_calls = ("add_transition", "add_effect", "add_filter", "add_animation",
                  "add_group_animation", "add_bubble")
    issues: "list[str]" = []

    def blocks(node):
        """该节点下所有**语句块**（模块体/函数体/循环体/if 体…），只取直接语句。"""
        for _, value in _ast.iter_fields(node):
            if isinstance(value, list) and value and all(isinstance(x, _ast.stmt) for x in value):
                yield value
            if isinstance(value, _ast.stmt):
                yield from blocks(value)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, _ast.AST):
                        yield from blocks(item)

    def call_of(stmt):
        if isinstance(stmt, _ast.Expr) and isinstance(stmt.value, _ast.Call):
            return stmt.value
        if isinstance(stmt, _ast.Assign) and isinstance(stmt.value, _ast.Call):
            return stmt.value
        return None

    for body in blocks(tree):
        added = {}
        for stmt in body:
            call = call_of(stmt)
            if call is None or not isinstance(call.func, _ast.Attribute):
                continue
            method = call.func.attr
            recv = call.func.value
            if method == "add_segment":
                if call.args and isinstance(call.args[0], _ast.Name):
                    added.setdefault(call.args[0].id, stmt.lineno)
                continue
            if method in late_calls and isinstance(recv, _ast.Name) and recv.id in added:
                issues.append(
                    f"第 {stmt.lineno} 行 `{recv.id}.{method}(...)` 写在第 {added[recv.id]} 行 "
                    f"`add_segment({recv.id}, …)` **之后** ⇒ 草稿里会变成悬空引用"
                    f"（`assert_no_dangling` FAIL）⇒ 把转场/特效/滤镜/动画**移到入轨之前**"
                    f"（同一段素材的所有挂载都在 add_segment 前完成）")
        if len(issues) >= 3:
            break
    return issues


def _preflight_enum_members() -> dict:
    """⑦ 用「枚举类名 → 合法成员名」——**运行时枚举库里所有 Enum 子类**（⛔ 不写死会漂移的表）。

    2026-10-31 真机：`font=FontType.特粗黑` 直接 AttributeError 白跑一轮，而预检报的是
    `ok checks=8` —— 因为当时名单是**手写的 12 类**，`FontType` 恰好不在其中 ✗。
    ⇒ 遍历 `vars(lib)` 里所有 Enum 子类；手写表只做**兜底**（库改结构 / 取不到时仍覆盖常见几类）。
    """
    out = {}
    try:
        import enum as _enum
        import inspect as _inspect
        import pyJianYingDraft as lib
        for name, cls in vars(lib).items():
            if _inspect.isclass(cls) and issubclass(cls, _enum.Enum) and cls is not _enum.Enum:
                out[name] = set(getattr(cls, "__members__", {}) or {})
    except Exception:                                              # noqa: BLE001
        out = {}
    fallback = ("TrackType", "TransitionType", "FilterType", "FontType", "TextIntro",
                "TextOutro", "TextLoopAnim", "VideoSceneEffectType",
                "VideoCharacterEffectType", "StickerAnimationType",
                "AudioSceneEffectType", "ToneEffectType", "MaskType")
    try:
        import pyJianYingDraft as lib
        for name in fallback:
            if name in out:
                continue
            cls = getattr(lib, name, None)
            if cls is not None:
                out[name] = {n for n in dir(cls) if not n.startswith("_")}
    except Exception:                                              # noqa: BLE001
        pass
    return out


def _preflight_seconds(value) -> "float | None":
    """把 `"1.5s"` / `"800ms"` 这种**带单位**的时间字面量换成秒；⛔ 裸数字一律不认（那是 ② 那条的事）。"""
    if not isinstance(value, str):
        return None
    match = re.match(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s)\s*$", value)
    if not match:
        return None
    num = float(match.group(1))
    return num / 1000.0 if match.group(2) == "ms" else num


def _preflight_statement_nodes(stmt):
    """语句**自身**的表达式节点（不下钻嵌套语句体：`if` 的判断算，`if` 的 body 不算）。"""
    import ast as _ast
    out, stack = [], [stmt]
    while stack:
        node = stack.pop()
        out.append(node)
        for child in _ast.iter_child_nodes(node):
            if isinstance(child, _ast.stmt):
                continue
            stack.append(child)
    return out


def _preflight_slices(tree, materials) -> "list[str]":
    """⑧ 源切片范围超出素材时长 —— **只在能确定素材时**说话（第 8 类）。

    为什么（2026-10-31 真机）：`material_too_short` 前后让模型白跑 **5 次**
    （`trange("3.40s","9.00s")` 打在 6.00s 的素材上；它改完又打 `4.50s~7.70s` ⇒ 同样的错）。
    这类错在**跑之前**就能从源码 ＋ 事实算出来 ⇒ 提前点名，⛔ 不拦、只告警。

    ⛔ 判据必须**保守**（误报比不报更糟）：
      · 素材只认**视频/音频**（图片没有"时长不够"这回事）；
      · 只认同一条语句里**恰好一个**素材（字面量名 或 `NAME = "x.mp4"` 别名）；
      · 只认**带单位**的时间字面量（裸数字交给 ② 那条）。
    """
    import ast as _ast
    durations = {}
    for mat in materials or []:
        try:
            name = str(mat.get("name") or "")
            dur = float(mat.get("duration_s") or 0)
        except (TypeError, ValueError):
            continue
        if name and dur > 0 and str(mat.get("kind") or "") in ("video", "audio"):
            durations[name] = dur
    if not durations:
        return []
    alias = {}
    for node in _ast.walk(tree):
        if isinstance(node, _ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], _ast.Name) \
                and isinstance(node.value, _ast.Constant) \
                and isinstance(node.value.value, str) \
                and node.value.value in durations:
            alias.setdefault(node.targets[0].id, node.value.value)
    issues = []
    for stmt in _ast.walk(tree):
        if not isinstance(stmt, _ast.stmt):
            continue
        nodes = _preflight_statement_nodes(stmt)
        names = set()
        for node in nodes:
            if isinstance(node, _ast.Constant) and isinstance(node.value, str) \
                    and node.value in durations:
                names.add(node.value)
            elif isinstance(node, _ast.Name) and node.id in alias:
                names.add(alias[node.id])
        if len(names) != 1:
            continue
        material = next(iter(names))
        dur = durations[material]
        for node in nodes:
            if not isinstance(node, _ast.Call):
                continue
            fn = node.func
            fname = (fn.attr if isinstance(fn, _ast.Attribute) else
                     fn.id if isinstance(fn, _ast.Name) else "")
            if fname != "trange" or len(node.args) < 2:
                continue
            start = _preflight_seconds(node.args[0].value) \
                if isinstance(node.args[0], _ast.Constant) else None
            end = _preflight_seconds(node.args[1].value) \
                if isinstance(node.args[1], _ast.Constant) else None
            if end is None:
                continue
            if end > dur + 1e-3:
                issues.append(
                    f"第 {node.lineno} 行 从「{material}」（{dur:.2f}s）切到 {end:.2f}s 超出素材时长 ⇒ "
                    f"终点必须 ≤ {dur:.2f}s（例：trange(\"{(start or 0.0):.2f}s\", \"{dur:.2f}s\")）；"
                    "⛔ 别把整段往前挪 —— 要更长就重复拼接该段或加变速")
            elif start is not None and start >= dur - 1e-3:
                issues.append(
                    f"第 {node.lineno} 行 从「{material}」（{dur:.2f}s）的 {start:.2f}s 起切 ⇒ "
                    f"起点已经到片尾 ⇒ 起点必须 < {dur:.2f}s")
    return issues


def _preflight_import_names(tree) -> "list[str]":
    """⑩ `from pyJianYingDraft import X` 里 X 不存在 —— 开跑前点名。

    2026-11-13 真机：模型写 `from pyJianYingDraft import Color`（库里没有这个名字）⇒ ImportError
    白跑一轮。⛔ 只查 `from pyJianYingDraft import …` 这一种字面量写法（别名、`import *`、
      子模块导入都不看；库里真有同名子模块也放行）。
    """
    import ast as _ast
    import difflib
    import importlib.util
    import pyJianYingDraft as lib
    names = {n for n in vars(lib) if not n.startswith("_")}
    issues: "list[str]" = []
    for node in _ast.walk(tree):
        if not isinstance(node, _ast.ImportFrom) or node.level or node.module != "pyJianYingDraft":
            continue
        for alias in node.names:
            name = alias.name
            if name == "*" or name in names:
                continue
            try:
                if importlib.util.find_spec(f"pyJianYingDraft.{name}") is not None:
                    continue
            except (ImportError, ValueError):
                pass
            near = difflib.get_close_matches(name, sorted(names), n=1, cutoff=0.75)
            hint = f"；是不是 `{near[0]}`？" if near else ""
            issues.append(f"第 {node.lineno} 行 `from pyJianYingDraft import {name}` —— "
                          f"库里没有这个名字{hint} ⇒ 改写真实名或删掉（顶层导出见 "
                          "`references/api-quickref.md`）")
    return issues


def _preflight(src: str, script_name: str, materials: "list[dict] | None" = None) -> "list[str]":
    """⭐ §23.153：脚本**开跑前**先看一眼（`ast.parse`，**不执行**）—— 只告警，⛔ 不改行为、⛔ 不拦。

    为什么值得（第二十一轮真机：5 次失败**全是名字/形状类**）：
      · 每次失败 = 一次完整草稿渲染 ＋ 一轮模型往返（改脚本、重跑、再检查）；
      · 而这些错在**跑之前**就能从源码看出来 ⇒ 提前说一句，最坏也只是多一行字。
    ⛔ 一条都不许升级成 FAIL：预检会误报（动态写法、别名导入），把误报变成失败比不预检更糟。
    ⑥ 类名字/形状错 ＋ ⑧「切片超出素材时长」（**只在给了事实、且能确定素材时**才查）
    ＋ ⑩「`from pyJianYingDraft import X` 里 X 不存在」。
    返回人话列表（空 = 没发现问题）。
    """
    import ast as _ast
    issues: "list[str]" = []
    try:
        tree = _ast.parse(src)
    except SyntaxError as exc:
        # ⭐ 2026-10-31 真机（快闪那一轮）：**U+FEFF（UTF-8 BOM）** 连撞两次、每次白跑一轮 ✗。
        #    成因几乎总是「用 PowerShell 整体回写 .py」：`Set-Content -Encoding UTF8` 与
        #    `[IO.File]::WriteAllText(..., [Text.Encoding]::UTF8)` 默认**带 BOM** ⇒ Python 第 1 行就过不去。
        #    ⇒ 不只说"先修它"，直接把**修法**给到（与 §23.162 的纪律同一条）。
        _bom = ""
        if "U+FEFF" in str(exc.msg):
            _bom = ("（文件开头是 **UTF-8 BOM** —— 通常是用 PowerShell 整体回写 .py 造成的："
                    "`Set-Content -Encoding UTF8` / `[IO.File]::WriteAllText(..., UTF8)` 默认带 BOM。"
                    "修法：用 **edit 工具**改；必须 PowerShell 写回时传 "
                    "`New-Object System.Text.UTF8Encoding($false)` 去掉 BOM；⛔ 别整体重写 ✗）")
        return [f"语法就过不去（第 {exc.lineno} 行）：{exc.msg}{_bom} ⇒ 这一轮必定白跑，先修它"]
    known = _preflight_known_classes()
    enums = _preflight_enum_members()
    # ── ① 顶层覆盖注入（`DRAFT_FOLDER = ...`）────────────────────────────────────
    for node in tree.body:
        targets = []
        if isinstance(node, _ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, _ast.Name)]
            value = node.value
        elif isinstance(node, _ast.AnnAssign) and isinstance(node.target, _ast.Name):
            targets = [node.target.id]
            value = node.value
        else:
            continue
        if "DRAFT_FOLDER" in targets:
            issues.append(f"第 {node.lineno} 行自己给 `DRAFT_FOLDER` 赋值 ⇒ **覆盖了调用方注入**"
                          "（注入的是真实草稿目录；覆盖后可能写进别处）⇒ 删掉这行直接用注入值")
    # ── ②③⑤⑥ 逐节点：调用/字符串 ────────────────────────────────────────────────
    for node in _ast.walk(tree):
        if isinstance(node, _ast.Call):
            fn = node.func
            fname = (fn.attr if isinstance(fn, _ast.Attribute) else
                     fn.id if isinstance(fn, _ast.Name) else "")
            # ① `sys.exit(` / `exit(` —— 执行器只认"跑完"，提前退出等于把检查全跳过
            if fname in ("exit", "_exit"):
                issues.append(f"第 {node.lineno} 行调了 `{fname}()` ⇒ 脚本会**提前结束**"
                              "（草稿可能没 save、检查一条都不跑）⇒ 去掉它，正常跑完")
            # ② `tim("800")` / `trange(0, 800)` 这类**没有单位**的时间参数
            if fname in ("tim", "trange"):
                for arg in node.args:
                    if (isinstance(arg, _ast.Constant) and isinstance(arg.value, str)
                            and arg.value.strip().replace(".", "", 1).isdigit()):
                        issues.append(f"第 {node.lineno} 行 `{fname}(\"{arg.value}\")` 没有时间单位"
                                      "（⛔ 会被当成 0 或微秒）⇒ 写 `\"800ms\"` / `\"0.8s\"`")
            # ⑥ `from_name("…")`（枚举成员名的字符串形式）
            if fname == "from_name" and node.args \
                    and isinstance(node.args[0], _ast.Constant) \
                    and isinstance(node.args[0].value, str):
                pool = set().union(*enums.values()) if enums else set()
                if pool and node.args[0].value not in pool:
                    issues.append(f"第 {node.lineno} 行 `from_name(\"{node.args[0].value}\")` "
                                  "在库里找不到同名成员（名字要**逐字**对上）")
            # ③ 不存在的关键字参数（只查我们能确定签名的那几个类）
            cls_name = (fname if fname in known else
                        (fn.id if isinstance(fn, _ast.Name) and fn.id in known else ""))
            if cls_name:
                allowed = known[cls_name]
                for kw in node.keywords:
                    if kw.arg and kw.arg not in allowed:
                        issues.append(f"第 {node.lineno} 行 `{cls_name}(..., {kw.arg}=...)` "
                                      f"没有这个参数（可用：{_short_list(sorted(allowed))}）")
        # ⑥ 枚举成员名（`TrackType.video2` 这类：⛔ 不一定写在调用里，单独看属性节点）
        # ⛔ 2026-10-31 真机误报：`TextIntro.from_name("…")` 里的 `.from_name` 被当成成员名 ⇒
        #    "TextIntro.from_name 不是库里的成员名（可用：…145 个）" —— 它是**类方法**，
        #    提示面（enums-quickref.md:160）就在教模型这么写 ⇒ 这类属性必须放行。
        if isinstance(node, _ast.Attribute) and isinstance(node.value, _ast.Name) \
                and node.value.id in enums and node.attr not in enums[node.value.id] \
                and node.attr != "from_name":
            members = enums[node.value.id]
            # 大表（FontType 798 个）不硬塞 8 个"可用"——那 8 个是字母序开头的，容易误导；
            # 给指针（常用清单真存在：`references/enums-quickref.md §2.1`）。
            how = (f"共 {len(members)} 个，常用清单见 `references/enums-quickref.md` ✓"
                   if len(members) > 50 else f"可用：{_short_list(sorted(members))}")
            issues.append(f"第 {node.lineno} 行 `{node.value.id}.{node.attr}` 不是库里的成员名（{how}）")
        # ⑤ 字符串里混进 `\a`（真实事故：`trange("0s", "\a1.7s")` 打成了控制字符）
        if isinstance(node, _ast.Constant) and isinstance(node.value, str):
            if "\a" in node.value or "\x07" in node.value:
                issues.append(f"第 {node.lineno} 行字符串里有控制字符 `\\a`（它之后的内容会跑偏）"
                              "⇒ 检查是不是想打反斜杠或路径分隔符")
    # ── ⑧ 切片范围超出素材时长（有事实才查；只认能确定素材的那一种写法）───────────────────
    if materials:
        issues.extend(_preflight_slices(tree, materials))
    # ── ⑨ 片段级素材挂晚了（转场/特效/滤镜/动画写在 add_segment 之后 ⇒ 悬空引用）─────────
    issues.extend(_preflight_segment_order(tree))
    # ── ⑩ `from pyJianYingDraft import X` 里 X 不存在（ImportError 白跑一轮）─────────────
    issues.extend(_preflight_import_names(tree))
    return issues


def _short_list(items, limit: int = 8) -> str:
    items = list(items)
    head = "、".join(items[:limit])
    return head + (f" 等 {len(items)} 个" if len(items) > limit else "")


def _report_preflight(script: str, script_name: str) -> None:
    """把预检结果打成 `[AJ] preflight` 行（干净时**只有一行**，⛔ 不刷屏）。"""
    try:
        started = time.time()
        materials = _facts_materials(os.environ.get("AJ_FACTS", ""))
        issues = _preflight(Path(script).read_text(encoding="utf-8", errors="replace"),
                            script_name, materials)
    except Exception as exc:                                       # noqa: BLE001
        aj_report.line("warn", value=f"preflight-skipped={type(exc).__name__}: {exc}")
        return
    ms = int((time.time() - started) * 1000)
    checks = 9 if materials else 8
    if not issues:
        aj_report.line("preflight", value="ok", checks=checks, ms=ms)
        return
    for msg in issues[:6]:
        aj_report.line("preflight", value="suspect", detail=msg)
    if len(issues) > 6:
        aj_report.line("preflight", value="suspect", detail=f"…还有 {len(issues) - 6} 条同类问题")
    aj_report.line("preflight",
                   value=f"{len(issues)}-suspects",
                   detail="⛔ 这只是**预检**不是失败：脚本照旧会跑；但上面几条很可能让它白跑一轮"
                          " ⇒ 先改再跑更省时间", ms=ms)


def _install_dry_save() -> None:
    """§3 工作 4（2026-11-02）：干跑时把 `ScriptFile.save()` 改写到**临时目录** ——
    runpy 全跑、草稿对象照常构建（内存级检查全跑），正式草稿目录不落 `draft_content.json`。

    ⛔ 只改 `save_path` 再还原：草稿对象的其余字段（时间线、素材登记）一个不动 ⇒
    落盘级检查（尾黑/画幅跨族/时长 binding/卡点对齐）改读 `_DRY_SAVED` 里的临时文件，
    判据与正式跑**同源同口径**。
    """
    global _DRY_DIR
    import pyJianYingDraft  # noqa: PLC0415
    if not _DRY_DIR:
        import tempfile  # noqa: PLC0415
        try:
            _DRY_DIR = tempfile.mkdtemp(prefix="aj-dry-")
        except Exception:                                       # noqa: BLE001
            return
    original = pyJianYingDraft.ScriptFile.save

    def _dry_save(self, *a, **k):
        keep = getattr(self, "save_path", None)
        tmp = os.path.join(_DRY_DIR, "%x.json" % id(self))
        try:
            self.save_path = tmp
            return original(self, *a, **k)
        finally:
            self.save_path = keep
            _DRY_SAVED[id(self)] = tmp

    pyJianYingDraft.ScriptFile.save = _dry_save


def _dry_cleanup(captured: list) -> None:
    """§3 工作 4：干跑收尾 —— 删掉 `create_draft` 在真实草稿目录里建的空壳文件夹
    （只有 draft_meta_info.json；`save` 已被改写到临时目录）＋ 临时目录本身。

    ⛔ 只删**本次捕获**的名字（`_version_draft_name` 保证同名旧草稿不会落进 captured，
    且干跑下它**绝不替换**既有草稿 ⇒ 捕获的名字都是本次新建的空壳 ✓），
    名字必须是单段安全名（防 `..` 越界 —— 草稿名来自脚本，不能全信）。
    """
    global _DRY_DIR
    if not _DRY:
        return
    for folder, name, _draft in captured or []:
        if not name or name in (".", "..") or name != Path(name).name:
            continue
        try:
            shutil.rmtree(Path(str(getattr(folder, "folder_path", ""))) / name,
                          ignore_errors=True)
        except Exception:                                       # noqa: BLE001
            pass
    if _DRY_DIR:
        shutil.rmtree(_DRY_DIR, ignore_errors=True)
        _DRY_DIR = ""


def _run_script(script: str, captured: list, flags: dict) -> "int | None":
    """原样执行脚本；返回 `None` 表示正常结束，否则返回 runner 错误码。

    `flags` 用来回收脚本里的**显式豁免**（例如 `allow_tail_gap = True`）——
    `runpy.run_path` 会返回脚本跑完后的 globals，这是唯一能看到它们的地方。
    """
    import pyJianYingDraft

    original = pyJianYingDraft.DraftFolder.create_draft

    def _wrapped(self, *args, **kw):
        # ⚠️ 必须转发 *args：真实签名是
        #     create_draft(self, draft_name, width, height, fps=30, *, ...)
        # 其中 width/height 是**必填位置参数**。写成 (self, name, **kw) 时，
        # 骨架恰好用关键字传所以看不出来，而 SKILL.md 展示的签名是位置参数 →
        # 原写法直接 TypeError，还会被下面的 except 归因成"模型脚本的错"。
        # ── §23.57「每次调整都建新草稿」（2026-10-18 用户实测要求）─────────────────
        # 剪映**不会**识别对**已有**草稿的改动（改完必须重启剪映才看得到，体感很差 ✗）；
        # 而**新建**一个草稿，剪映立刻就在草稿列表里认出来 ✓。⇒ 目标同名草稿已存在时，
        # 自动改成 `名字_v2` / `_v3`…。**零额外 token**：模型照旧写同一个名字即可，
        # 不需要它记住这条规矩（记规矩 = 每步都花 token，还可能忘）。
        args, kw, renamed = _version_draft_name(self, args, kw)
        draft = original(self, *args, **kw)
        name = renamed or (args[0] if args else kw.get("draft_name", "?"))
        captured.append((self, name, draft))
        # §23.107 归属标记：写进草稿目录 ⇒ 下次同名重跑可以安全替换自己的中间版本。
        # ⛔ 干跑不落盘 ⇒ 不写标记（空壳会被 `_dry_cleanup` 收走，标了反而误导下次替换）。
        if not _DRY:
            _mark_generated(Path(str(getattr(self, "folder_path", ""))) / name)
        # ── §8.4 画幅绑定（2026-10-15 接线）─────────────────────────────────
        # 此前 `assert_binding` 是**死代码**（不在 ALL_CHECKS、aj_run 也不调用）⇒ 画幅校验为零。
        # 这里用**模型请求的画幅**（create_draft 的第 2/3 个位置参数）跟「素材事实画布」比 ——
        # 比拿每个素材的宽高去比精确得多：图片素材与画布比例不同是**正常**的（靠缩放放置）。
        try:
            if len(args) >= 3:
                req_w, req_h = args[1], args[2]
            else:
                req_w, req_h = kw.get("width"), kw.get("height")
            # ⭐ §3 工作 4：**本次请求的画布**记进 flags（与画幅 binding 同一个数值源 ✓）。
            if isinstance(req_w, (int, float)) and isinstance(req_h, (int, float)):
                flags.setdefault("canvas", [req_w, req_h])
            hard, soft = _canvas_verdict(req_w, req_h, os.environ.get("AJ_FACTS", ""))
            # ⭐ 2026-11-20 用户裁决：画布只是环境/构图选择 ⇒ 一律提示，不拦成片。
            for msg in list(hard) + list(soft):
                bucket = flags.setdefault("canvas_advisories", [])
                if msg not in bucket:
                    bucket.append(msg)
        except Exception as exc:                                # noqa: BLE001
            # 画幅判定**绝不能**拖垮整次任务：算不出来就当没这项判据
            aj_report.line("warn", value=f"canvas-check-skipped={type(exc).__name__}")
        return draft

    pyJianYingDraft.DraftFolder.create_draft = _wrapped
    # §23.62：文字/贴纸片段的 speed 素材补登记（消除"悬空引用"误报）。装在脚本跑之前；
    # 它只**补登记**、不改变任何既有素材，所以**无需还原**（而且它自己带幂等守卫）。
    _patch_register_speed_refs()
    # §23.63：`tim("800")` 静默返 0 的防呆（只告警、不改行为）—— 同样是"把病因说出来"而不是让模型猜
    _patch_tim_guard()
    # §23.64：`local_material_id` 补丁原本只装在 `main()` 里 ⇒ 任何**直接调 `_run_script`** 的路径
    # （回归夹具、将来的复用入口）会**悄悄少一个补丁**。它自带幂等守卫，所以在这里再装一次是免费的保险。
    _patch_video_material_local_id()
    # ⭐ §23.153：**跑之前**先看一眼源码（7 类名字/形状类错）——干净时只打一行，可疑时逐条点名。
    #    ⛔ 只告警、绝不改行为：预检会误报（动态写法/别名导入），把误报变成失败比不预检更糟。
    _report_preflight(script, Path(script).name)
    # §3 工作 4：干跑时把 `ScriptFile.save()` 改写到临时目录（runpy 全跑、内存级检查全跑、
    #    正式草稿目录不落盘）。与上面三个补丁同一位置同一理由：装在脚本跑之前。
    if _DRY:
        _install_dry_save()
    try:
        # 🔑 注入调用方已算好的事实（§3 注入契约）——脚本无需自己解析草稿目录。
        g = runpy.run_path(script, run_name="__main__", init_globals=_injected_globals())
        flags["allow_tail_gap"] = bool(g.get("allow_tail_gap"))
        # 2026-10-16（移植自 v2 迭代轮）：补第二处豁免回收 —— `json_beat_sync` 的报错文案教模型
        # 「写 allow_beat_sync = True」，但这里原来只回收 allow_tail_gap ⇒ 模型照做无效，陷入
        # 「报错 → 照报错改 → 还是同样报错」的重试循环，每轮白烧一次草稿生成 + 全套检查。
        # 两条豁免必须在同一个地方回收：漏一条，等于教模型写一段永远不生效的代码。
        flags["allow_beat_sync"] = bool(g.get("allow_beat_sync"))
        flags["allow_pacing"] = bool(g.get("allow_pacing"))
        # §8.4 binding ②/③（2026-10-22）：两条新检查的**脚本级豁免**也在同一个地方回收
        # （⛔ 漏一条 = 模型照着报错文案写了豁免却仍被判失败 ⇒ 白烧一轮重试，见上面那条注释）。
        flags["allow_duration_miss"] = bool(g.get("allow_duration_miss"))
        flags["allow_av_gap"] = bool(g.get("allow_av_gap"))
        # §8.4 画幅跨族（2026-10-22，§23.100）：竖素材入轨 + 横画布 ⇒ 提示（2026-11-20 起不判失败）；
        # 写这一条只为静音提示 —— 与上面两条同一条回收链路（漏回收 = 模型照提示文案写了却不生效）。
        flags["allow_aspect_mix"] = bool(g.get("allow_aspect_mix"))
        # 想法 1（2026-10-23 类型规约层）：两条 advisory 的**脚本级豁免**也走同一条回收链路
        # （⛔ 漏一条 = 模型照着提醒文案写了豁免却仍不生效 ⇒ 白烧一轮重试，见上两条注释）。
        flags["allow_genre_pacing"] = bool(g.get("allow_genre_pacing"))
        flags["allow_genre_silence"] = bool(g.get("allow_genre_silence"))
        # §7.1②：脚本可以声明本次调性族（不写就不检查；写错给一条自愈提示）
        flags["tone_family"] = str(g.get("TONE_FAMILY") or "").strip()
        # ⭐ §23.153：语音两条 advisory 的**脚本级豁免**走同一条回收链路
        # （漏回收 = 模型照着提醒写了豁免却不生效 ⇒ 白跑一轮；这条咬过三次，见上面注释）。
        flags["allow_speech_sync"] = bool(g.get("allow_speech_sync"))
        flags["allow_subtitle_sync"] = bool(g.get("allow_subtitle_sync"))
        # ── §5 分级器（2026-10-22）：脚本把**用户原话**照抄给调用方，调用方自己算档位 ────────
        # ⭐ 与 `TONE_FAMILY` 完全同一个契约：模型只**转述**，判定全在调用方代码里（§5.2 硬要求）。
        #    `AJ_TARGET_SECONDS` 是可选的显式通道（比原话解析更权威；两者取有值者，
        #    ⛔ 都不写 ⇒ 时长 binding 那条**不判**，判据不得比现实更严）。
        flags["aj_request"] = str(g.get("AJ_REQUEST") or "").strip()
        # ⭐ §23.140：原话里带**控制字符** ⇒ 立刻回一句（真机实证：`"D:\assets"` 里的 `\a`
        #    被 Python 转义成 BEL ⇒ 调用方拿到坏路径 ✗）。⛔ 不替它猜着还原 ✗，只给修法 ✓。
        _req_note = aj_checks.request_control_char_note(flags["aj_request"])
        if _req_note:
            aj_report.line("warn", value=_req_note)
        try:
            flags["aj_target_seconds"] = float(g.get("AJ_TARGET_SECONDS") or 0) or None
        except (TypeError, ValueError):
            flags["aj_target_seconds"] = None
    except SystemExit as exc:
        if exc.code in (0, None):
            # ⛔ 2026-10-19（外部评审第 2 条，实测确认）：`runpy.run_path` 一抛 SystemExit，上面那几行
            #    豁免回收**全部跳过** ⇒ allow_tail_gap / allow_beat_sync / allow_pacing / TONE_FAMILY
            #    静默失效 —— 模型照着报错文案写了豁免、却仍被判失败 ⇒ 白烧一轮（正是 D8 最恨的循环）。
            #    ⇒ 抓不到 globals 就**响亮说出来**，并给一条可照抄的修法。
            aj_report.line(
                "warn",
                value=(
                    "script-exit-zero 脚本用 sys.exit(0) / SystemExit 提前结束了 ⇒ "
                    "**豁免声明无法回收**（allow_tail_gap / allow_beat_sync / allow_pacing / "
                    "allow_duration_miss / allow_av_gap / allow_aspect_mix / allow_genre_pacing / "
                    "allow_genre_silence / TONE_FAMILY / AJ_REQUEST 本次全部失效）。"
                    "修法：**删掉脚本里的 sys.exit()**，让脚本自然跑到结尾；"
                    "豁免声明与 TONE_FAMILY / AJ_REQUEST 写在模块顶层即可正常生效。"
                ),
            )
        else:
            aj_report.fail("script-exit", code=exc.code)
            return aj_report.EXIT_RUNNER_ERROR
    except Exception as exc:
        aj_report.fail("script-exception")
        # ⭐ §23.148（第二十轮真机 ✗）：**先把"一句话结论"打到 stdout** ✓ ——
        #    真机 trace 里模型连着好几步是「Show exception traceback」/「Show error detail」✗
        #    （它得回头去翻 stderr 里那坨 traceback ✓ 而 stderr 在真机上还**可能是乱码** ✗）。
        #    ⇒ stdout 上直接给 `类型: 消息`（截 300 字 ✓），traceback 仍留在 stderr 备用 ✓。
        #    ⛔ 不改 rc ✗（`script-exception` 那条 fail 已经定了失败 ✓）。
        try:
            _one = re.sub(r"\s+", " ", str(exc)).strip()
            aj_report.line("warn", value=(
                f"script-exception {type(exc).__name__}: {_one[:300]}"
                + (" …" if len(_one) > 300 else "")
                + (f"（今天第 {_RUN_NO} 次运行）" if _RUN_NO else "")
                + "（完整 traceback 在 stderr ✓ 这一行就够定位了 ⇒ 别再去翻输出 ✗）"))
            # ⭐ §23.158（L2 欠账·失败防抖）：**同一个错连续第 2 次起**加一句"先一次性读全再改"。
            #    真机病根：模型对同一个错只改一个字符就重跑（一轮烧掉十几步）⇒ 它其实不知道"这已经是第 N 次"。
            #    签名只取「类型 ＋ 首行消息」，⛔ 不含行号/路径（那些一变就被当成新错，防抖就失效 ✗）。
            _sig = f"{type(exc).__name__}: {_one[:160]}"
            # ⚠️ `_run_script` 里**没有** `facts_path` 这个局部名（它只在 `main()` 里）⇒ 必须自己取一次，
            #    否则 NameError 会被下面那个 `except Exception: pass` **静默吃掉**（第一次实现就踩了这个 ✗）。
            _dbf = aj_checks.note_failure(os.environ.get("AJ_FACTS", ""), _sig)
            if int(_dbf.get("count") or 0) >= aj_checks.RUN_STATE_DEBOUNCE_AT:
                aj_report.line("warn", value=aj_checks.debounce_note(_dbf["count"], _sig))
        except Exception:                                       # noqa: BLE001
            pass
        # 2026-10-16：能一眼改对的报错，额外给一条精确 warn（不影响 rc）
        try:
            _hint_script_exception(exc, _track_summary(captured))
        except Exception:                                       # noqa: BLE001
            pass                                                # 提示绝不能拖垮错误路径
        traceback.print_exc(file=sys.stderr)
        return aj_report.EXIT_RUNNER_ERROR
    finally:
        pyJianYingDraft.DraftFolder.create_draft = original   # 还原，避免污染
    return None


def _recent_draft_json(since: float) -> "list[Path]":
    """B 方案：找出 `since` 之后写入的 `draft_content.json`。"""
    folder = aj_env.draft_folder_or_empty()
    if not folder:
        return []
    found = []
    try:
        children = list(Path(folder).iterdir())
    except OSError:
        return []
    for child in children:
        candidate = child / "draft_content.json"
        try:
            if candidate.is_file() and candidate.stat().st_mtime >= since:
                found.append(candidate)
        except OSError:
            continue
    return sorted(found)


def _material_dur_s(m: dict) -> float:
    """素材时长（秒）：事实里是 `duration`（µs）；夹具可能只给 `duration_s`。"""
    try:
        us = m.get("duration") or 0
        if not us:
            us = float(m.get("duration_s") or 0) * 1e6
        return round(float(us) / 1e6, 4)
    except (TypeError, ValueError):
        return 0.0


def _bgm_beats(facts_path: str) -> dict:
    """卡点网格 = **音频素材（BGM）**的 onset。

    ⛔ 不能用"鼓点最密的素材"：实测 `loud.mp4` 有 **28** 个零散 onset，比 `music.wav` 的 19 个还多 ⇒
       拿它当网格会把 2.500s 这种明显没卡上的切点判成"离某个 onset 只差 39ms"（检查被冲淡甚至漏判）。
    卡点卡的是**音乐**，所以优先取 `kind == "audio"` 的素材。

    ⭐ L1 欠账：值从"onset 列表"改成**整个 beats 字典**（仍含 `onsets`）——
       长素材只解前 `BEAT_MAX_SECONDS`（120s），`covered_s` 必须跟着走，卡点检查才能在
       覆盖范围外**不判**（⛔ 别把"没测"说成"没对上"）。消费者一律走 `aj_checks._onsets_of()`。
    """
    try:
        facts = _facts_json(facts_path)
    except Exception:                                            # noqa: BLE001
        return {}
    mats = [m for m in (facts.get("materials") or []) if (m.get("beats") or {}).get("onsets")]
    pick = [m for m in mats if m.get("kind") == "audio"] or mats
    out = {}
    for m in pick:
        b = dict(m.get("beats") or {})
        b["duration_s"] = _material_dur_s(m)
        b["audio_base"] = Path(str(m.get("path") or "")).name.lower()
        out[str(m.get("name"))] = b
    return out


def _bgm_songs(facts_path: str) -> dict:
    """本机缓存歌（§23.91 剪映曲库缓存，事实键 `local_bgm`）→ `{显示名: beats 字典}`。

    ⭐ 2026-11-02 真机（运动会 vlog 轮）：模型用缓存歌当 BGM（210 拍/144s），而
    `_bgm_beats` 只认素材夹音频（music.wav 19 拍）⇒ 拍点对齐**完全失检**、只能豁免 ✗。
    缓存歌的 `beat_times_ms` 是**毫秒**（`.beat` 文件全曲覆盖 ⇒ `covered_s` = 歌长 ✓）。
    ⛔ 这首歌**用不用**由 `_draft_beats` 按草稿实际引用的音频定 ✗（不能无条件并进网格：
    素材夹音乐在场时，稠网格会把检查整体冲淡 —— 见 `json_beat_sync` 的选网格注释）。
    """
    try:
        facts = _facts_json(facts_path)
    except Exception:                                            # noqa: BLE001
        return {}
    out = {}
    for song in (facts.get("local_bgm") or {}).get("songs") or []:
        if not isinstance(song, dict):
            continue
        _audio = str(song.get("audio") or "")
        _base = Path(_audio).name
        _ms = song.get("beat_times_ms")
        if not _base or not isinstance(_ms, list):
            continue
        xs = sorted({round(float(x) / 1000.0, 4)
                     for x in _ms if isinstance(x, (int, float))})
        if len(xs) < 2:
            continue
        try:
            _dur = float(song.get("duration_s") or 0)
        except (TypeError, ValueError):
            _dur = 0.0
        out[f"本机缓存BGM({_base})"] = {
            "onsets": xs, "covered_s": _dur, "source": "local_bgm",
            "audio_base": _base.lower(),
            "beat_taps": len(xs)}
    return out


def _material_grid(facts_path: str, name: str) -> dict:
    """按素材名取它的拍点网格（`{素材名: beats}`）；找不到/没 onset ⇒ `{}`。

    ⭐ 2026-11-11 真机：素材自带音乐用 ffmpeg 抽成 `aj_beat_music_*.wav` 再入轨 ⇒ 草稿音频名
    与任何素材都对不上，`_draft_beats` 退回 `music.wav` 的网格 ⇒ 卡点检查**判错参照系**。
    """
    want = str(name or "").strip().lower()
    if not want:
        return {}
    try:
        facts = _facts_json(facts_path)
    except Exception:                                            # noqa: BLE001
        return {}
    for m in facts.get("materials") or []:
        if not isinstance(m, dict):
            continue
        _n = str(m.get("name") or "").strip()
        _p = Path(str(m.get("path") or "")).name
        if want not in (_n.lower(), _p.lower()):
            continue
        b = m.get("beats")
        if isinstance(b, dict):
            b = dict(b)
            b["duration_s"] = _material_dur_s(m)
            b["audio_base"] = _p.lower()
            return {_n or _p: b}
        return {}
    return {}


def _draft_beats(content: dict, facts_path: str, spec=None) -> dict:
    """拍点网格跟「草稿里**实际用**的 BGM」走（⭐ 2026-11-02 真机失检的修法）。

    草稿 `materials.audios` 的文件名命中 `local_bgm.songs[].audio` ⇒ 用**那首歌**的网格
    （其余音效不进网格 ⇒ 不冲淡 ✓）；命中某个素材（如 `music.wav`）⇒ 用**该素材**的网格；
    抽轨场景（spec 写 `bgm.mode=material`，草稿音频是临时 wav）⇒ 用**源素材**的网格；
    都没命中 ⇒ 退回素材夹音频（`_bgm_beats` ✓）。
    检查 / 质量画像 / 样片偏差共用这一份 ⇒ 口径同源（§5 同口径纪律）。
    ⭐ next50：选中的网格再按**草稿音频轨的实际摆放**平铺（短 BGM 循环铺满时，
    单遍 onset 会把后面的切点全判偏）；见 `aj_checks.placed_beat_grid`。
    """
    def _placed(grids: dict) -> dict:
        out = {}
        for key, value in (grids or {}).items():
            if not isinstance(value, dict):
                out[key] = value
                continue
            try:
                dur = float(value.get("duration_s") or value.get("covered_s") or 0)
            except (TypeError, ValueError):
                dur = 0.0
            out[key] = aj_checks.placed_beat_grid(
                content, value, dur, value.get("audio_base") or "") if dur > 0 else value
        return out

    try:
        audios = ((content or {}).get("materials") or {}).get("audios") or []
    except Exception:                                            # noqa: BLE001
        audios = []
    names = set()
    for a in audios:
        if isinstance(a, dict) and str(a.get("path") or ""):
            names.add(Path(str(a.get("path") or "")).name.lower())
    if not names:
        return _placed(_bgm_beats(facts_path))
    hit = {}
    for key, value in _bgm_songs(facts_path).items():
        if value.get("audio_base") in names:
            hit[key] = value
    if hit:
        return _placed(hit)
    for _n in names:
        _g = _material_grid(facts_path, _n)
        if _g:
            return _placed(_g)
    if spec is None:
        try:
            _sf = aj_checks.spec_path(facts_path)
            spec, _err = aj_checks.load_spec(_sf) if _sf else (None, "")
        except Exception:                                        # noqa: BLE001
            spec = None
    try:
        _g = (spec.get("globals") or {}).get("bgm") if isinstance(spec, dict) else {}
    except Exception:                                            # noqa: BLE001
        _g = {}
    if isinstance(_g, dict) and str(_g.get("mode") or "").strip().lower() == "material":
        _grid = _material_grid(facts_path, _g.get("file"))
        if _grid:
            return _placed(_grid)
    return _placed(_bgm_beats(facts_path))


def _script_uses_beats(script: str) -> bool:
    """脚本是否**引用了 `AJ_BEATS`** —— 这是"它自称在做卡点"的唯一可靠信号。

    ⛔ 卡点对齐检查必须以此为门槛：普通拼接的切点本来与鼓点无关，一律检查会大面积误报。
    """
    try:
        return "AJ_BEATS" in Path(script).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def _facts_canvas(facts_path: str, explicit_only: bool = False) -> "dict | None":
    """取「预期画布」用于 §8.4 画幅绑定。

    优先读事实里显式的 canvas / canvas_size / resolution / video_canvas；
    ⛔ 探针目前**不写**这些键（它只写每个素材的 width/height）⇒ 必须能从素材推断，
    否则这个检查在生产里会退化成**死代码**（2026-10-15 踩到）。
    推断口径 = 素材宽高的**众数**（§8.4 原意：「画幅取素材原生比例」）。
    """
    if not facts_path:
        return None
    try:
        data = _facts_json(facts_path)
    except Exception:                                          # noqa: BLE001
        return None
    for key in ("canvas", "canvas_size", "resolution", "video_canvas"):
        v = data.get(key)
        if isinstance(v, dict) and (v.get("width") or v.get("height")):
            return {"width": v.get("width"), "height": v.get("height")}
        if isinstance(v, (list, tuple)) and len(v) == 2:
            return {"width": v[0], "height": v[1]}
    if explicit_only:
        return None
    counts: "dict[tuple, int]" = {}
    for mat in data.get("materials") or []:
        if (mat or {}).get("kind") != "video":
            continue
        w, h = mat.get("width"), mat.get("height")
        if w and h:
            counts[(w, h)] = counts.get((w, h), 0) + 1
    if not counts:
        return None
    (w, h), _n = max(counts.items(), key=lambda kv: kv[1])
    return {"width": w, "height": h}


def _climax_warn(path, facts_path: str) -> None:
    """§7.4 锚点原则：只 warn，不影响 rc；读不到就静默跳过。

    ⭐ §23.97：**音频侧与视觉侧共用这一条 warn 通道**（同一前缀 `climax_anchor`）——
      提示面（SKILL §2.13b）与 warn 名单（§0.5）都只认这一个词，不新增第二个名字就是"不造第二套"。
      · 音频侧 `json_climax_advice`：音乐最响那一段有没有被处理；
      · 视觉侧 `json_visual_anchor_advice`：**画面高光**（`visual.highlights`）那一段有没有被处理。
      ⚠️ 事实文件与草稿 JSON 只读一次、两个判据共用（零额外 IO）；两条判据各自独立 try，
        一条出问题不会把另一条一起吞掉。
    """
    if not facts_path:
        return
    try:
        content = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        facts = _facts_json(facts_path)
    except Exception:                                       # noqa: BLE001
        return
    mats = facts.get("materials") or []
    for check in (aj_checks.json_climax_advice, aj_checks.json_visual_anchor_advice):
        try:
            for msg in check(content, mats):
                aj_report.line("warn", value=f"climax_anchor {msg}")
        except Exception:                                   # noqa: BLE001
            continue


def _tone_warn(path, family: str) -> None:
    """§7.1② 关系约束：只 warn，不影响 rc；读不到草稿就静默跳过。"""
    if not family:
        return
    try:
        content = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except Exception:                                       # noqa: BLE001
        return
    try:
        for msg in aj_checks.json_tone_family(content, family):
            aj_report.line("warn", value=f"tone_conflict {msg}")
    except Exception:                                       # noqa: BLE001
        return


def _material_advice_warn(draft_json: Path, facts_path: str) -> None:
    """§7.3 素材驱动规则：读落盘 JSON 看**实际用了哪些素材**，按事实给建议。

    ⚠️ 必须是 `[AJ] warn`（**不进 problems ⇒ 不影响 rc**）—— 选材/调色是审美判断，
       不是"脚本写错了"，判 FAIL 会逼模型白跑（§坑-33 / §坑-40 的教训）。
    """
    if not facts_path:
        return
    try:
        facts = _facts_json(facts_path)
        content = json.loads(draft_json.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return
    except Exception as exc:                                    # noqa: BLE001
        aj_report.line("warn", value=f"material-advice-skipped={type(exc).__name__}")
        return
    for msg in aj_checks.json_material_advice(content, facts.get("materials") or []):
        aj_report.line("warn", value=msg)


def _pacing_warn(draft_json: Path, allow: bool) -> None:
    """§7.5：读落盘 JSON 算节奏，**只发 warn**（不进 problems ⇒ 不影响 rc）。

    ⚠️ 为什么读 JSON 而不是 draft 对象：判据要和验收器/实测口径一致（都是这份 JSON），
       而且**对象级拿不到** `materials.transitions` 这类原始结构。
    """
    try:
        content = json.loads(draft_json.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        # 草稿根本没保存 —— 这件事 `assert_draft_saved` 已经 FAIL 得很清楚，
        # 这里再 warn 一次纯属重复噪声（2026-10-16 跑回归时看到 C_忘save 就是这种）。
        return
    except Exception as exc:                                    # noqa: BLE001
        aj_report.line("warn", value=f"pacing-unreadable={type(exc).__name__}")
        return
    for msg in aj_checks.json_pacing(content, allow=allow):
        aj_report.line("warn", value=msg)
    guide = aj_checks.json_pacing_guidance(content)
    if guide:
        aj_report.line("warn", value=guide)


def _facts_aspects(facts_path: str) -> "list[tuple]":
    """事实里**所有**素材的 (w, h)（含图片）+ 显式画幅 —— 判定「草稿比例跟任何素材都对不上」。"""
    if not facts_path:
        return []
    try:
        data = _facts_json(facts_path)
    except Exception:                                          # noqa: BLE001
        return []
    out = []
    c = _facts_canvas(facts_path, explicit_only=True)
    if c and c.get("width") and c.get("height"):
        out.append((c["width"], c["height"]))
    for mat in data.get("materials") or []:
        w, h = (mat or {}).get("width"), (mat or {}).get("height")
        if w and h and (w, h) not in out:
            out.append((w, h))
    return out


def _canvas_verdict(req_w, req_h, facts_path: str) -> "tuple[list, list]":
    """§8.4 画幅判定的**两档语义**。返回 (硬问题, 建议)。

    ⚠️ **真机教训（2026-10-16，速查版 §二.40）**：原实现拿「素材宽高的**众数**」当期望，
       把**合法的竖屏草稿**判成 FAIL（`D:\materials` 横版素材占多数，用户明确要竖屏）⇒
       模型被迫白跑两轮。**众数只是猜测，不能当硬判据**（§坑-33：判据不得比现实更严）。
    现行口径：
      · 事实里有**显式画幅**（调用方知道项目分辨率）⇒ 权威值 ⇒ 不一致算**硬问题**（影响 rc）；
      · 只有素材宽高 ⇒ 不一致**只给建议**（warn，不影响 rc），
        而且只在草稿比例跟**任何**素材都对不上（2% 容差）时才提醒 —— 混合画幅目录不再误报。
    """
    hard, soft = [], []
    if not (req_w and req_h):
        return hard, soft
    ratio = req_w / req_h
    explicit = _facts_canvas(facts_path, explicit_only=True)
    if explicit and explicit.get("width") and explicit.get("height"):
        if abs(ratio - explicit["width"] / explicit["height"]) > 0.02:
            hard.append(f"canvas_mismatch draft={req_w}x{req_h}({ratio:.3f})"
                        f" expect={explicit['width']}x{explicit['height']}"
                        f"({explicit['width'] / explicit['height']:.3f})"
                        f"（修法：create_draft 的画幅要跟事实里给的项目画幅一致）")
        return hard, soft
    aspects = _facts_aspects(facts_path)
    if not aspects:
        return hard, soft
    best, dist = None, 9.9
    for w, h in aspects:
        d = abs(ratio - w / h)
        if d < dist:
            best, dist = (w, h), d
    if dist > 0.02:
        n = "、".join(f"{w}x{h}" for w, h in aspects[:6])
        soft.append(f"canvas_unmatched draft={req_w}x{req_h}({ratio:.3f})"
                    f" 素材里没有相近比例（最近 {best[0]}x{best[1]}={best[0] / best[1]:.3f}；"
                    f"素材共 {n}）—— 这是**建议不是错误**：若有意做成这个画幅（如加边框/留黑），忽略即可")
    return hard, soft


def _advisory(check_name: str, found: "list[str]") -> None:
    """降级检查：读数与修法照发，但**不进 problems**（不影响 rc）。

    2026-11-20 用户裁决：拍点对齐 / 画幅跨族 / 音画等长是**创作选择**，不是坏片 ——
    它们拦下的只是"和工程口径不一样"，却逼模型为合规重排结构。保留读数，去掉否决权。
    """
    for msg in found:
        aj_report.line("warn", value=f"{check_name} {msg}（提示，不判失败）")


def _check_json(path: Path, beats: dict, allow_tail_gap: bool = False,
                allow_beat_sync: bool = False, expect_seconds=None,
                allow_duration_miss: bool = False, allow_av_gap: bool = False,
                allow_aspect_mix: bool = False, named_materials=None,
                named_only: bool = False, allow_material_scope: bool = False
                ) -> "tuple[list[str], list[str]]":
    """返回 `(硬问题, 提示)`：兜底路径与主路径**同源**，只是提示不参与 rc。"""
    try:
        content = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:                                   # noqa: BLE001
        return ([f"unreadable_draft_json={exc}"], [])
    hard = (aj_checks.json_dangling_refs(content) + aj_checks.json_empty_segments(content)
            + aj_checks.json_tail_gap(content, allow=allow_tail_gap))
    # ⭐ 2026-11-20 用户裁决：检查层只留**语法/结构**。以下全是内容/要求类读数 ⇒ 只提示：
    soft = ([f"assert_binding {m}"
             for m in aj_checks.json_binding(
                 content, _facts_canvas(os.environ.get("AJ_FACTS", ""), explicit_only=True))]
            + [f"assert_output_duration {m}"
               for m in aj_checks.json_output_duration(
                   content, expect_seconds, allow=allow_duration_miss)]
            + [f"assert_material_scope {m}"
               for m in aj_checks.json_named_materials(
                   content, named_materials, only=named_only, allow=allow_material_scope)]
            + [f"assert_aspect_clash {m}"
               for m in aj_checks.json_aspect_clash(content, allow=allow_aspect_mix)]
            + [f"assert_beat_sync {m}"
               for m in aj_checks.json_beat_sync(content, beats, allow=allow_beat_sync)]
            + [f"assert_av_duration {m}"
               for m in aj_checks.json_av_duration(content, allow=allow_av_gap)])
    return hard, soft


def _patch_video_material_local_id() -> None:
    """调用方侧猴子补丁：给 `VideoMaterial` 补上**非空** `local_material_id`。

    2026-10-19（外部同质产品 jianying-editor-skill 对照所得，完整证据见
    `aj_checks.json_local_material_ids` 的 docstring）：上游 0.3.0 的 `local_materials.py:123`
    把它写成 `""`，而剪映引擎（`VECreator.dll` / `videoeditor.dll` 字符串表实测命中）会读它。

    ⚠️ 为什么必须**改类**、而不是在 `_injected_globals()` 里塞一个新名字：
       `init_globals` 只是初始值 —— 脚本自己那句 `from pyJianYingDraft import VideoMaterial`
       会把它盖掉 ⇒ 又变成「配了但没生效」（本项目招牌失败模式，见 `_injected_globals` 的告警）。
       这与本模块开头「用猴子补丁包装 `DraftFolder.create_draft` 捕获草稿对象」是同一手法。

    ⚠️ 只在值**为空**时补：未来上游若自己修好（或脚本显式赋了值），这里自动让路。
    """
    try:
        import pyJianYingDraft
        material_cls = pyJianYingDraft.VideoMaterial
    except Exception as exc:                                    # noqa: BLE001
        aj_report.line("warn", value=f"local-material-id-patch-skipped={type(exc).__name__}: {exc}")
        return
    if getattr(material_cls, "_aj_local_material_id_patched", False):
        return
    original_init = material_cls.__init__

    def _init_with_local_material_id(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        try:
            if not str(getattr(self, "local_material_id", "") or "").strip():
                path = str(getattr(self, "path", "") or "")
                stem = os.path.splitext(os.path.basename(path))[0]
                # 兜底顺位：文件名 stem（同类产品的修法，已被其 CHANGELOG 记为修复项）
                # → material_id → 常量。空串是**明确有害**的那一种，非空即可；
                # 更精确的语义（剪映拿它匹配什么）等真机复现再定，不在这里猜。
                self.local_material_id = (
                    stem or str(getattr(self, "material_id", "") or "") or "aj_local")
        except Exception as exc:                                # noqa: BLE001
            aj_report.line("warn", value=f"local-material-id-fill-failed={type(exc).__name__}")

    material_cls.__init__ = _init_with_local_material_id
    material_cls._aj_local_material_id_patched = True


def _facts_json(facts_path: str) -> dict:
    """整份事实（规划产物要用 `local_bgm` ✓ 素材在 `materials` ✓）。读不出 ⇒ 空 dict（⛔ 不抛 ✗）。

    ⚠️ 与 `_facts_materials` 的分工：那个只要素材（判档用 ✓），这个要**整份**（BGM 分叉用 ✓）。
    ⛔ 缺席是常态 ⇒ 一律降级成"没有可说的分叉"，⛔ 绝不拖失败 ✗。

    ⚠️ **每次读盘、不做快照**（2026-11-12）：一开始想缓存成"一次运行一份快照"，但脚本/用例
    会在同一进程里重写事实并要求立刻读到（`SP` 语音用例就是这样）⇒ 快照会让它们看到旧值。
    跨会话串味交给 `facts_workspace_verdict`（运行前自证）＋ 同夹运行锁，⛔ 不靠缓存。
    """
    try:
        data = json.loads(Path(facts_path).read_text(encoding="utf-8-sig"))
    except Exception:                                           # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def _facts_materials(facts_path: str) -> "list[dict]":
    """事实里的素材列表（分级器与 ③ 输出时长 binding 都要它）。读不到 ⇒ 空列表（不误报）。"""
    if not facts_path:
        return []
    return _facts_json(facts_path).get("materials") or []


def _facts_materials(facts_path: str) -> "list[dict]":
    """事实里的素材列表（分级器与 ③ 输出时长 binding 都要它）。读不到 ⇒ 空列表（不误报）。"""
    if not facts_path:
        return []
    return _facts_json(facts_path).get("materials") or []


def _film_line(path) -> None:
    """⭐ §23.128（F10，2026-10-26 真机用例 6/7）：把**交付实体**的实际读数打一行出来 ✓。

    起因：模型收尾**凭记忆**汇报 —— 脚本写 15 秒 ✓、草稿实测 15.000s ✓，它对外说「20 秒」✗；
    同轮还把 6/9 个切点超 150ms 说成「卡在鼓点网格上」✗。
    ⇒ 实体读数摆在它收尾必读的位置 ✓（照抄就不会错 ✓，零 token ✓）。
    ⛔ 读不出来 ⇒ 过去是**静默不打印** ⇒ 事后分不清"没出片"与"读数读不到"（§23.180 真机：
    两轮明明 `[OK] 草稿 … 已生成` + `[AJ] result value=ok`，却没有 film 行）。
    ⇒ 现在：**重试几次**（DLP 在写入时会短暂换掉文件视图）后仍读不到，就打一条
    `film-unreadable` warn，明确说"读不出"而不是"没出片"。
    ⛔ 绝不用脚本里的常量顶替实体 ✗。
    """
    import time
    content = None
    last = None
    for wait in (0.0, 0.05, 0.15):
        if wait:
            time.sleep(wait)
        try:
            content = json.loads(Path(path).read_text(encoding="utf-8-sig"))
            break
        except Exception as exc:                            # noqa: BLE001
            last = exc
            content = None
    if content is None:
        aj_report.line("warn", value=(
            "film-unreadable 草稿已生成，但读不到 draft_content.json 的实际读数"
            f"（{type(last).__name__}: {str(last)[:60]}）"
            " ⇒ ⛔ 别凭记忆汇报时长/段数，如实说读数缺失"))
        return
    value = aj_checks.film_summary(content)
    if value:
        aj_report.line("film", value=value)
    else:
        aj_report.line("warn", value=(
            "film-unreadable draft_content.json 解析为空（没有可统计的视频段？）"
            " ⇒ ⛔ 别凭记忆汇报时长/段数"))
    # ⭐ 2026-11-11 真机：卡点片按拍细分时会出现 0.027s 的碎屑格 ⇒ 在 film 行后立刻点名
    #    （建议型：⛔ 不进判据/不影响 rc）。
    for _sliver in aj_checks.json_sliver_segments(content):
        aj_report.line("warn", value=_sliver)
    # ⭐ 2026-11-01（对标 erduo 的 hash 复用）：**重跑是否什么都没变** —— 口播轮同一个收尾脚本
    #    连续成功跑了 4 次，而 `run=#3/#4` 早就打出来了 ⇒ 病根是"看见了没有后果"。
    #    ⇒ 与上一次形状完全一致时打一条 warn。⛔ 只警告、不进判据、不影响 rc。
    try:
        _hist = aj_checks.note_last_film(os.environ.get("AJ_FACTS", ""),
                                         aj_checks.draft_fingerprint(content),
                                         round_id=_ROUND_ID)
    except Exception:                                       # noqa: BLE001
        _hist = {}
    # ⛔ 判据**不看** `_RUN_NO`：`same` 本就是跨轮累计的，再拿"本轮第几次"卡一道，
    #    就会漏掉"上一轮剪过一次、这一轮又原样跑"（2026-11-01 T3 真机就是这么漏的 ✗）。
    #    改法：同轮 ⇒ 说「本轮连续第 N 次」；跨轮 ⇒ 说「和上一轮那次一样」。都只警告。
    if int((_hist or {}).get("same") or 0) >= 2:
        _same_round = bool(_hist.get("round")) and _hist.get("round") == _hist.get("prev_round")
        _head = (f"本轮连续第 {_hist.get('same')} 次" if _same_round else "和**上一轮**那次形状完全一样")
        # ⭐ 2026-11-01：**这条也得进 `[AJ] result`** —— 真机实测模型会用 `Select-String` 把自己的输出
        #    过滤成「preflight|check|result|warn value=(白名单)」⇒ 这行 warn 被滤掉，它看不见"白跑"，
        #    于是又白跑一次 ✗。挂在 result 行上是**它必读**的面（任何过滤都会留 result）。
        global _LAST_NOOP
        _LAST_NOOP = int(_hist.get("same") or 0)
        aj_report.line("warn", value=(
            f"no-op 这份草稿{_head}（指纹 {_hist.get('fp')}）⇒ 这次运行**没有改变任何东西**。"
            "要么你以为改了但改动没进这次执行（回去改脚本、确认写的是同一个文件），"
            "要么这就是重出一遍（那就不必再跑第三次）。⛔ 同一份脚本再跑一遍不会变出别的结果 —— "
            "要变就改代码，不要变就收尾"))


def _quality_line(draft_json: Path, beats: dict, facts_path: str = "") -> None:
    """§5 工作 6（2026-11-02）：draft 质量画像 → `[AJ] quality` 行。

    建议型（⛔ 不进判据、不影响 rc）：把「剪得怎么样」的实体读数摆到收尾必读的位置，
    模型照着抄就不会再凭记忆说「切点全对齐」✗。读不到/算不出 ⇒ 一个字不说（⛔ 不打印空行）。
    """
    try:
        content = json.loads(draft_json.read_text(encoding="utf-8-sig"))
    except Exception:                                       # noqa: BLE001
        return
    # ⭐ 2026-11-02 真机：切点对齐率必须与 `assert_beat_sync` **同一首 BGM**（草稿实际 BGM 驱动）——
    #    否则质量行 16%（music.wav 网格）而检查按缓存歌网格 ⇒ 两行互相打架 ✗。
    #    ⚠️ **同一首 ≠ 同一口径**：检查用「拍 ∪ 半拍」+ 容忍 3 刀（`BEAT_SYNC_MAX_BAD`），
    #    质量行报裸 onset 贴合度 ⇒ 率低而检查 ok 是正常的（两个读数测的不是同一件事）。
    eff = _draft_beats(content, facts_path) if facts_path else beats
    value = aj_checks.quality_line(aj_checks.draft_profile(content, eff))
    if value:
        aj_report.line("quality", value=value)


def _motion_line(draft_json: Path) -> None:
    """`[AJ] motion`：草稿**实际落下的**滤镜/特效/动画/转场名字。

    起因（2026-11-06 真机）：收尾汇报把「复古甜心」说成「暖光晕」—— 凭记忆改叫法，
    用户按名字在剪映里找不到。名字只从落盘 JSON 读；读不到/全空 ⇒ 一个字不说。
    """
    try:
        content = json.loads(Path(draft_json).read_text(encoding="utf-8-sig"))
    except Exception:                                       # noqa: BLE001
        return
    value = aj_checks.motion_line(content)
    if value:
        aj_report.line("motion", value=value)


def _grade(flags: dict) -> "dict | None":
    """§5 分级器（2026-10-22）：**同一份实现**在执行期再算一次，并打印判定行。

    为什么执行期也要算（而不是只在感知期算一次）：
      · 感知期拿不到需求（§5.2 的「需求明确度 / 取舍空间」两栏需要用户原话）⇒ 只有到了脚本
        声明了 `AJ_REQUEST` / `AJ_TARGET_SECONDS` 的这一刻，**最终档**才算得出来；
      · 它同时是 ③ 输出时长 binding 的**同一个数值源**（`target_seconds` ⇒ 校验成片总时长）
        —— 一个 parse 喂三个消费者（分级、binding、告知文案），⛔ 不做第二套解析；
      · 归档 §5「判定必须可复核」：每次运行都打 `[AJ] grade …`，回归用例可直接断言。
    ⛔ 任何异常都只降级成一条 warn（分级**绝不能**把一次剪辑任务拖失败）。

    ⭐ 2026-10-22 真机修正（档案 §23.100）：**一次运行只认一个最终档**。
      需求期 `aj_rescan.py --grade` 已经算好最终档并**冻结**（`aj-grade-freeze.json`）⇒ 这里
      **只读冻结**（签名一致就直接用它的 tier/allow/announce、不再重算），否则同一个运行里会出现
      「告知一个档 / 读图许可另一个档」（真机实测：先是 T2/yes，出草稿时变成 T1/no）。
      历史表**只在这里记、且每一代冻结只记一次**（冻结里的 `recorded` 位）⇒ 本运行刚写下的那条
      永远影响不到本运行，只影响下一个运行（那才是 §5.4「同类需求降级」的本意）。
    """
    try:
        facts_path = os.environ.get("AJ_FACTS", "")
        hist_path = aj_env.history_path(facts_path) if facts_path else ""
        freeze_path = aj_checks.grade_freeze_path(facts_path)
        freeze = aj_checks.load_freeze(freeze_path)
        # ⭐ §23.148：计数已经由 `main()` 开头的 `_bump_run_no()` 做掉了 ✓ 这里**只读** ✓
        #    ⛔ 不再在这里计数 ✗ —— 真机第二十一轮 5 次执行失败、计数只记到 2 ✗，正因为
        #    `_run_script` 在 `_grade` **之前**跑：脚本一抛异常，这一整段根本不执行 ✗。
        request = flags.get("aj_request", "")
        _resolved = resolve_host_request(facts_path)
        _script_req = str(request or "").strip()
        request = _resolved or _script_req
        if (_resolved and _script_req
                and aj_checks.request_round_id(_resolved) != aj_checks.request_round_id(_script_req)):
            aj_report.line("warn", value=(
                "script-request-stale=脚本 AJ_REQUEST 与调用方原话不是同一轮 ⇒ 以调用方原话为准"
                "（模板里残留的旧 AJ_REQUEST 不再参与 binding；⛔ 不需要改脚本）"))
        # ⭐ 草稿级 binding（时长 / 只剪点名素材）与分级器统一读这一份；见 §3.1。
        flags["host_request"] = request
        materials = _facts_materials(facts_path)
        # ⭐ next49：`[AJ] beats` 提示行必须跟 **spec 声明的 BGM** 同源（见下面的节拍网格块）。
        _spec = None
        try:
            _sf = aj_checks.spec_path(facts_path) if facts_path else ""
            if _sf and Path(_sf).is_file():
                _spec, _ = aj_checks.load_spec(_sf)
        except Exception:                                   # noqa: BLE001
            _spec = None
        # ⭐ §23.145（第十五轮真机 ✗）：这一轮模型**没先跑 `--grade`** ⇒ 冻结档是这里
        #    `save_freeze` 刚建的 ⇒ 只有**模型复述**的 `AJ_REQUEST` ✓ 没有权威原话 ✗
        #    ⇒ 轮次指纹退化成"复述指纹"✓（P0-1 最怕的那条路）。
        # ⭐ §23.156（L5-①）：**先看调用方意图监听**（`aj-intent.json`）—— 它是调用方自己从会话日志里
        #    抄下来的**真人原话** ⇒ 有就用它当权威原话（并写回冻结档，后续判据都用它）✓。
        if not str((freeze or {}).get("request_host") or "").strip():
            _intent = aj_checks.intent_request(facts_path)
            if _intent.get("text"):
                freeze = dict(freeze or {})
                freeze["request_host"] = str(_intent["text"])
                aj_report.line(
                    "intent",
                    value=(f"权威原话取自调用方意图监听 hash={_intent.get('hash') or '-'} ⇒ "
                           f"`{aj_checks.request_brief(_intent['text'])}`"
                           f"（⛔ 不是模型复述 ✓；它已写回冻结档，轮次判据用的就是这句）"))
            else:
                aj_report.line("warn", value=(
                    "request-host-missing=没有登记**用户原话原文**（权威副本）⇒ 本轮轮次判据只能用"
                    "脚本里的 `AJ_REQUEST` ＝ 模型复述（⛔ 不是原话 ✗）；下次请**第一步**就跑 "
                    "`python aj_rescan.py --grade \"<用户原话原文>\"`，并**原样**传进去"))
        # ⭐ §23.129（F14，2026-10-27 真机用例 8）：用户**点名**的素材 ＋「只剪」排他语义 ⇒
        #    每轮都摆出来（零 token ✓）。真机教训：模型**接着改上一轮的模板**时，时长与结构都换了、
        #    **唯独 `MATERIALS` 槽位没换** ✗ ⇒ 14 段里 6 段是没点名的 sharp/silent/s2 ✗，
        #    而收尾汇报**一个字没提** ✗（最典型的静默偏离 ✓）⇒ 先让它**每轮都看见**这条约束 ✓。
        _named = aj_checks.named_materials(request, materials)
        _named_only = aj_checks.named_materials_only(request)
        # ⭐ next35：档位不再参与生产路径 —— 这里只算输入事实（signature / seen / 素材形态），
        #    ⛔ 不读冻结档的 tier/allow（旧档缺这些键也不会炸）。
        grade = aj_checks.grade_overall(
            materials, request, flags.get("aj_target_seconds"),
            history=aj_checks.load_history(hist_path))
        _sample_frames = aj_checks.sample_opening_frames(_facts_json(facts_path))
        # ⭐ 2026-11-06：读图清单 = 素材批次（granted ≤20）＋ 样片开场帧（granted_extra ≤12）
        _granted_paths = aj_checks.freeze_grants(freeze)
        if not _granted_paths:
            # 没有冻结档时按同一口径现算：素材 ≤20 ＋ 样片 ≤12（⛔ 样片不挤占素材预算）
            _granted_paths = [str(f.get("path")) for f in aj_checks.granted_frames(
                materials, limit=aj_checks.READ_FRAMES, priority=_named)]
            _granted_paths += [str(f.get("path")) for f in _sample_frames
                               if isinstance(f, dict) and f.get("path")][:aj_checks.SAMPLE_OPEN_MAX_READ]
        # ⭐ 2026-11-10 真机：冻结档早于样片分析时，`[AJ] input` 仍要并上活事实里的样片帧
        _granted_paths = aj_checks.union_sample_grants(_granted_paths, _facts_json(facts_path))
        _granted_paths = aj_checks.reachable_frames(_granted_paths)
        granted = []
        for _p in _granted_paths:
            _pp = Path(str(_p))
            try:
                _at = float(_pp.stem)
            except (TypeError, ValueError):
                _at = None
            granted.append({"material": _pp.parent.name, "at": _at, "path": str(_p)})
        frames_n = len(granted)
        sample_n = sum(1 for f in granted if str(f.get("material") or "").startswith("sample-"))
        aj_report.line("input", value=(
            f"request={aj_checks.request_brief(request)} signature={grade.get('signature') or ''} "
            f"clips={(grade.get('material') or {}).get('clips')} "
            f"conflicts={(grade.get('material') or {}).get('conflicts')} ratio={grade.get('ratio')} "
            f"seen={'yes' if grade.get('seen') else 'no'}"))
        aj_report.line("input", value=(
            f"frames={frames_n}（素材 {frames_n - sample_n} + 样片 {sample_n}；"
            f"预算 {aj_checks.READ_FRAMES} 素材 + ≤{aj_checks.SAMPLE_OPEN_MAX_READ} 样片）"))
        if not frames_n:
            aj_report.line("warn", value=(
                "input-frames-unreachable 本运行没有可用的关键帧路径（可达 0 条）⇒ "
                "画面类问题只能如实说看不到，⛔ 不许猜"))
        # ⭐ §23.132（F2，2026-10-27 真机 §7.E）：**把名单本身发给它** ✓ ——
        #   上面那段注释原写着"⛔ 只报数字、⛔ 不给路径" ✗，那一轮真机证明那个决定是**错的** ✓：
        #   模型看不到名单 ⇒ 它**按模式猜** `<帧根>\<素材名>\3.00.jpg` ✓（3.00 是发放率最高的那个时间戳 ✓）
        #   ⇒ 实测 8 张里蒙对 4 张 ✓、**猜错时间戳 2 张** ✗（`s1` 发的是 0.85 它读 1.20 ✓；
        #   `s2` 发的是 2.50 它读 3.00 ✓）、另外 **5 张压根没发放过** ✗（vertical / silent / test / still.png ✓
        #   —— 名字都是从素材清单里抄来的 ✓）⇒ **5 次 read_image 直接失败** ✗，白烧 5 步 ✓；
        #   已发放的 `loud.mp4\2.50.jpg` 它反而**一次没读** ✗（不吻合它那个模式 ✓）。
        #   ⛔ 这**不是**"故意越界" ✗，是"不知道名单长什么样" ✓ ⇒ 修法是**公布名单** ✓ 而不是堵 ✓
        #   （⛔ 堵只会让它继续猜 ✗，而它猜出来的判断其实是对的 ✓ —— 见 §23.128 那 3 张样片帧 ✓）。
        #   ⭐ 体积：只发**相对名**（`blur.mp4\3.00.jpg` ≈ 20 B/张 ⇒ 8 张约 160 B ✓）＋ 帧根**只说一次** ✓；
        #   模型本来就会拼绝对路径 ✓（它就是那样猜的 ✓），所以相对名够用 ✓。
        if frames_n:
            #    ⚠️ 形状（2026-10-27 实测 ✓ ⛔ 别猜）：`granted_frames` 返回的是 **`list[dict]`**
            #    （`reading_frames` 的原样 ✓ 每项形如 `{'material': 'clip.mp4', 'at': 1.0, 'path': …}` ✓），
            #    而冻结档里存的是**字符串** ✓ ⇒ **两种形状都要认** ✓
            #    （我第一版直接 `Path(str(item))` ✗ ⇒ 打出了 `clip.mp4\1.00.jpg'}` 这种垃圾 ✗ ——
            #     是**回归日志**里看出来的 ✓，夹具本身没断言这行的内容 ✗ ⇒ 所以下面补了断言锁 ✓）。
            _rels, _root = [], ""
            for _f in granted:
                _p = ""
                if isinstance(_f, dict):
                    _p = str(_f.get("path") or "")
                    _rel = "%s\\%s" % (_f.get("material") or "?", Path(_p).name) if _p else \
                        "%s@%ss.jpg" % (_f.get("material") or "?", _f.get("at"))
                else:
                    _p = str(_f)
                    _pp = Path(_p)
                    _rel = "%s\\%s" % (_pp.parent.name, _pp.name)
                _rels.append(_rel)
                if not _root and _p:
                    _root = str(Path(_p).parent.parent)
            aj_report.line("frames", value=(
                "本次**唯一**可读的关键帧（名单：%s ｜ 帧根 = %s）"
                "⇒ 绝对路径 = 帧根 \\ 上面那些相对名 ✓；"
                "⛔ 名单外的路径多数**根本不存在** ✓（那一轮实测 5 次全失败 ✗）"
                "⇒ 别照素材名猜时间戳（3.00 只是发放最多的那一个 ✓）"
                % ("、".join(_rels), _root)))
        # ⭐ §23.129（F14）：点名素材 ＋ 排他语义 ⇒ **每轮一行**（有才打 ✓ 没有就不打 ✓ 不打空行 ✓）。
        if aj_checks.named_materials_line(_named, _named_only):
            aj_report.line("materials",
                           value=(aj_checks.named_materials_line(_named, _named_only)
                                  + (" ⇒ binding 约束：成片**画面**只许用这些 ✓（要破例就先说明、"
                                     "把选择权交回用户 ✓）" if _named_only else "")))
        # ⭐ §23.128（F13，2026-10-26 真机用例 6/7）：**把节拍网格摆到它每轮都看得见的那一行上** ✓。
        #    起因：拿到「按鼓点卡点剪」这类需求时它会**自己去推**周期与相位 ✓，实测推错 —— 它把自己
        #    **刚打印过**的「onsets exactly 1.0s apart」推翻 ✗、自造了一个"1.2 秒网格" ✗ ⇒ 切点越往后
        #    越偏 ⇒ `beat_sync` 6/9 个超 150ms（最差 456ms）✗，而它汇报「卡在鼓点网格上」✗。
        #    调用方本来就有 `beats` ✓ ⇒ 直接把「首个（相位）/ 间隔（周期）」当结论给它 ✓（零 token ✓）。
        #    ⛔ 没有 BGM、或拿不到事实 ⇒ **不打印这一行** ✗（⛔ 不许打出空行，也不许编一个网格 ✓）。
        # ⭐ 2026-11-02 真机：本机缓存歌也**并进这一行**展示（它不在素材夹 ⇒ `_bgm_beats` 看不到）——
        #    模型用缓存歌当 BGM 时，网格/首拍/尾巴提示都在这里 ✓；pseudo 材料让
        #    `beat_grid_line` 的「音乐到 Xs」尾巴提示对缓存歌同样生效（duration = 歌长 ✓）。
        # ⭐ next49（2026-11-11 真机）：**有 spec 就只展示它声明的那条 BGM** —— 旧实现按「拍点最多」
        #    从全素材+缓存歌里挑，T2 卡点片 spec 用 `样片.mp4`（342 拍/首个 2.11s）却展示了
        #    `music.wav`（19 拍）+ 缓存歌（210 拍/首个 0.64s）⇒ 模型照 0.64/0.67 排刀 ⇒ 8/19 刀偏，
        #    白跑 2 轮。没写 spec 才回退旧汇总（旧路径不变 ✓）。
        _songs_here = _bgm_songs(facts_path) if facts_path else {}
        _spec_grid, _spec_extra = aj_checks.spec_bgm_grids(
            _facts_json(facts_path), _spec) if facts_path else ({}, [])
        if _spec_grid:
            _beats = aj_checks.beat_grid_line(_spec_grid, materials + _spec_extra)
        else:
            _beats = aj_checks.beat_grid_line(
                {**(_bgm_beats(facts_path) if facts_path else {}), **_songs_here},
                materials + [{"name": k, "duration": int((v.get("covered_s") or 0) * 1e6)}
                             for k, v in _songs_here.items()])
        if _beats:
            aj_report.line("beats", value=_beats)
        # ⭐ §23.128（F12）：**这一轮按了哪些放行** ✓ —— 放行本身是设计里的出口 ✓（不是错 ✓），
        #    ⛔ 但**用了必须说出来** ✗：实测里模型把被放行的失败汇报成「All checks pass」✗，而冻结里
        #    一个字都没留 ✗ ⇒ 事后**判不了**它是真达标还是把判据按住了 ✓。这一行 + 冻结里的 `allows`
        #    一起补上 ✓。⚠️ 排除 `allow_read_image`：那是**分级给的许可** ✓（`[AJ] grade` 行已经说了 ✓），
        #    ⛔ 不是"用放行盖住一条失败" ✗ ⇒ 混进来会把两种事说成一件事 ✓。
        _allows = sorted(k for k, v in (flags or {}).items()
                         if k.startswith("allow_") and v and k != "allow_read_image")
        if _allows:
            # ⚠️ 日志里**只报中文名** ✓（`aj_checks.WAIVER_LABELS` ✓）—— 实测教训：原来把
            #    `allow_genre_silence` 原样打出来 ⇒ **含有** `genre_silence` ✗ ⇒ 把回归里
            #    「口播静音豁免」那条用例的禁止项撞了出来 ✗（日志词是共享命名空间 ✓）。
            #    未知项一律不写名字 ✓（写上就是给自己埋一颗撞判据的雷 ✓）。
            _shown = "、".join(x for x in (aj_checks.waiver_label(k) for k in _allows) if x)
            aj_report.line("waiver", value=(
                (_shown or f"{len(_allows)} 项") +
                " ⇒ 这一轮**有检查被放行** ✓：汇报里必须写明是哪一项、为什么 ✓，"
                "⛔ 不许说成全部达标 ✗（原件记在 aj-grade-freeze.json 的 allows ✓）"))
        # 冻结（这一代）+ 历史（**每一代只记一次**）
        # ⛔ 干跑不记（设计 §3「不进失败计数」）：排练不配动 grade 历史与冻结档。
        already = bool(grade.get("frozen")) and bool(freeze.get("recorded"))
        if not already and not _DRY:
            if hist_path:
                aj_checks.record_history(hist_path, grade.get("signature") or "")
            # ⚠️ 2026-10-26 真机用例抓到：这里**原来没传 `materials`** ✗ ⇒ `save_freeze` 按设计
            #    「不给 materials ⇒ 不写 budget/granted」（:2674）⇒ **刚冻结好的发放清单被这一行抹掉** ✗
            #    两个真实用例的冻结都因此缺 `granted`/`budget` 键 ⇒ 事后稽核 `audit-read-image.mjs`
            #    判不了「清单外读图」那一半（只能判超预算）。⭐ 补上就够：`save_freeze` 自己会做
            #    **同代合并**（签名一致 ⇒ 盘上那份 `granted` 继续有效 ✓）⇒ 点播帧也不会丢 ✓。
            #    ⛔ 事实读不到 ⇒ 传 `None`（**不写**这两个键 ✓），⛔ 不许把「不知道」写成「一条都没发」。
            _mats = (_facts_json(facts_path) or {}).get("materials")
            _sample_frames = aj_checks.sample_opening_frames(_facts_json(facts_path))
            # ⭐ §23.128（F12）：把**这一轮用过的放行**一并记进冻结 ✓（`_allows` 在上面按 `allow_*`
            #    扫出来了 ✓ —— 它就是 `_check_json` 那些豁免参数的同一个来源 ✓，⛔ 不另立一套 ✗）。
            aj_checks.save_freeze(freeze_path, grade, request, recorded=True,
                                  materials=_mats or None,
                                  sample_frames=_sample_frames,
                                  allows=_allows,
                                  # ⭐ 2026-11-20：点名素材每段 2 张（与展示行、注入侧同一份表）
                                  priority=_named,
                                  # ⭐ §23.143（第十三轮真机 ✗）：这里原来不传 `request_host` ⇒
                                  #    把 `--grade` 落下的**权威原话**覆盖没了 ✗（`save_freeze` 那边
                                  #    已改成"不给就沿用盘上"✓，这里再显式带上 ⇒ 双保险 ✓）。
                                  request_host=str((freeze or {}).get("request_host") or ""))
        # ⭐ §23.155（L4）：**模板目录可见性** —— 模型自己的 `.py` 模板在公共模板目录里，
        #    它常"忘了自己三天前写过什么"；列一行（名字 + 与当前样片 match/mismatch + 几天前），
        #    ⛔ 只列 ≤3 个、⛔ 不给全文（省上下文）。
        _tpl = aj_checks.templates_line(os.environ.get("AJ_TEMPLATES_DIR", ""),
                                       _sample_name())
        if _tpl:
            aj_report.line("templates", value=_tpl)
        return grade
    except Exception as exc:                                    # noqa: BLE001
        aj_report.line("warn", value=f"grade-skipped={type(exc).__name__}: {exc}")
        return None


def _genre(flags: dict) -> dict:
    """想法 1 §1.4③：**调用方侧内容类型判定**（零 token、必然生效）+ 打一行给模型看的结论。

    ⭐ 与 `TONE_FAMILY` / `AJ_REQUEST` 完全同一个契约：模型只**转述用户原话**（`AJ_REQUEST`），
       素材统计也用调用方自己那份事实 ⇒ 类型全在调用方代码里算（§5.2「判定必须可计算」）。
    ⛔ **绝不问用户**：判定不确定就 `genre=none` 走通用路径（§1.3/§1.4③ —— 阻塞式结构选择题
       已被反范围否决，不得复活）。
    ⛔ 与情绪族（§7.2 `TONE_FAMILY`）**正交**：类型定节奏/结构不变量，族定词汇选择。
    ⛔ 任何异常只降级成一条 warn（类型层**绝不能**把一次剪辑任务拖失败）。
    """
    try:
        g = aj_checks.classify_genre(
            flags.get("host_request") or flags.get("aj_request", ""),
            _facts_materials(os.environ.get("AJ_FACTS", "")))
        aj_report.line("genre", **aj_checks.genre_report_fields(g))
        return g
    except Exception as exc:                                    # noqa: BLE001
        aj_report.line("warn", value=f"genre-skipped={type(exc).__name__}: {exc}")
        return {}


def _genre_warn(draft_json: Path, genre: dict, allow_pacing: bool, allow_silence: bool,
                facts_path: str) -> None:
    """想法 1：类型层两条 **advisory**（warn，不进 problems ⇒ 不影响 rc）。

    ⚠️ 与 `_pacing_warn` 同一条理由：判据读**落盘 JSON**（和验收器/实测同口径），
       对象级拿不到 `materials.transitions` 这类原始结构。
    ⛔ 未分类（`decided=False`）⇒ 一个字都不说（通用路径）。
    """
    if not (genre or {}).get("genre"):
        return
    try:
        content = json.loads(draft_json.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return                                   # 没落盘这件事 assert_draft_saved 已经报过，不重复
    except Exception as exc:                                    # noqa: BLE001
        aj_report.line("warn", value=f"genre-pacing-unreadable={type(exc).__name__}")
        return
    try:
        for msg in aj_checks.json_genre_pacing(content, genre["genre"], allow=allow_pacing):
            aj_report.line("warn", value=msg)
    except Exception as exc:                                    # noqa: BLE001
        aj_report.line("warn", value=f"genre-pacing-skipped={type(exc).__name__}")
    try:
        for msg in aj_checks.json_genre_silence(content, genre["genre"],
                                                _facts_materials(facts_path), allow=allow_silence):
            aj_report.line("warn", value=msg)
    except Exception as exc:                                    # noqa: BLE001
        aj_report.line("warn", value=f"genre-silence-skipped={type(exc).__name__}")


def _speech_warn(draft_json: Path, facts_path: str,
                 allow_speech_sync: bool, allow_subtitle_sync: bool) -> None:
    """⭐ §23.153：**语音 ↔ 成片**两条 advisory —— 切点别切半句、字幕别自己编（⛔ 不影响 rc）。

    与 `_genre_warn` 同一条纪律：读**落盘 JSON**（和验收器同口径），
    没有口播 ⇒ 一个字都不说；任何异常只降级成一条 warn。
    """
    if allow_speech_sync and allow_subtitle_sync:
        return
    try:
        content = json.loads(draft_json.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return                                   # 没落盘这件事 assert_draft_saved 已经报过
    except Exception as exc:                                    # noqa: BLE001
        aj_report.line("warn", value=f"speech-sync-unreadable={type(exc).__name__}")
        return
    mats = _facts_materials(facts_path)
    if not allow_speech_sync:
        try:
            for msg in aj_checks.json_speech_sync(content, mats):
                aj_report.line("warn", value=msg)
        except Exception as exc:                                # noqa: BLE001
            aj_report.line("warn", value=f"speech-sync-skipped={type(exc).__name__}")
    if not allow_subtitle_sync:
        try:
            for msg in aj_checks.json_subtitle_sync(content, mats):
                aj_report.line("warn", value=msg)
        except Exception as exc:                                # noqa: BLE001
            aj_report.line("warn", value=f"subtitle-sync-skipped={type(exc).__name__}")


# ⭐ §23.154（L3）：偏差对比**逐条明细**的行数上限（超出的只报"还有几项"，然后给一条 top action）。
# 取值理由：`json_sample_deviation` 今天最多 7 项（①~⑦），6 行明细 + 1 行 top action 正好把
# "全都在偏"的一轮压到**不比原来多**的行数，同时保证最该改的那件事**一定看得见**。
SAMPLE_DEVIATION_MAX_LINES = 6


def _sample_facts() -> "dict | None":
    """事实里的**样片精简画像**（新键 `sample`）；没有 / 读不出 / 不是对象 ⇒ None。

    ⛔ 只读、绝不抛（画像缺席是常态，⛔ 绝不能把一次剪辑任务拖失败）。
    """
    facts_path = os.environ.get("AJ_FACTS", "")
    if not facts_path:
        return None
    try:
        return aj_checks.sample_compact_from_facts(
            json.loads(Path(facts_path).read_text(encoding="utf-8-sig")))
    except Exception:                                          # noqa: BLE001
        return None


def _sample_name() -> str:
    """本轮样片的**名字**（事实 `sample.sample.name`；没有 ⇒ 空串）—— 只给 `[AJ] templates` 用。"""
    smp = _sample_facts() or {}
    try:
        return str(((smp.get("sample") or {}).get("name")) or "")
    except Exception:                                             # noqa: BLE001
        return ""


def _speech_report() -> None:
    """⭐ §23.152：这一轮**有没有人声识别结果** ⇒ 有一行 `[AJ] speech`，没有就一个字不说。

    ⭐ 与 `[AJ] sample` 同一条理由：`speech` 只在零 token 通道（`AJ_FACTS`）里，等于"配了但模型
       看不见"；而它直接决定**按句切 / 挂不挂字幕**这两件每轮都要做的决定。
    ⛔ 只报能改变决策的数（几个人声 / 共多少秒 / 多少字 / 几条字幕）；明细留在事实里零 token 自取。
    ⛔ 任何异常只降级成一条 warn、⛔ 不影响 rc（与本节其它 advisory 同一口径）。
    """
    try:
        facts_path = os.environ.get("AJ_FACTS", "")
        if not facts_path or not Path(facts_path).is_file():
            return
        facts = _facts_json(facts_path)
        mats = (facts or {}).get("materials") or []
        voiced = [m for m in mats if isinstance(m, dict)
                  and (m.get("speech") or {}).get("has_speech")]
        if not voiced:
            return
        total = sum(float((m.get("speech") or {}).get("speech_s") or 0) for m in voiced)
        cues = sum(len((m.get("speech") or {}).get("cues") or []) for m in voiced)
        chars = sum(int((m.get("speech") or {}).get("chars") or 0) for m in voiced)
        names = "、".join(str(m.get("name")) for m in voiced[:3])
        more = f" 等 {len(voiced)} 个" if len(voiced) > 3 else ""
        aj_report.line(
            "speech", count=len(voiced), speech_s=round(total, 1), chars=chars, cues=cues,
            names=f"{names}{more}",
            values="人声已识别：切点尽量落在**段边界/停顿**（⛔ 别切半句话）；字幕用 `import_srt` 挂"
                   "（`srt_path` 在 `AJ_FACTS['materials'][i]['speech']`）；"
                   "⛔ 不要自己调识别接口、⛔ 不要自己编字幕文案")
    except Exception as exc:                                   # noqa: BLE001
        aj_report.line("warn", value=f"speech-report-skipped={type(exc).__name__}: {exc}")


def _sample_report(sample: "dict | None") -> None:
    """⭐ §23.116：这一轮**有没有样片画像** ⇒ 有就打在 `[AJ] sample` 上（一行）。

    ⭐ 为什么必须有这一行：同款要求是**数值**，模型写脚本时就得照它们剪 —— 只把画像塞进
       零 token 通道（`AJ_SAMPLE`）等于"配了但模型看不见"。所以这里打**一行摘要**并**点明
       数值在哪**（`AJ_SAMPLE` 零 token），细节仍不进上下文（⛔ 不刷屏；逐条同款要求由
       需求期的 `aj_probe.py --sample-request` 给）。
    ⛔ 没有画像 ⇒ 一个字都不说；任何异常只降级成一条 warn、⛔ 不影响 rc。
    """
    if not sample:
        return
    try:
        info = sample.get("sample") or {}
        rh = sample.get("rhythm") or {}
        tr = sample.get("transitions") or {}
        al = sample.get("beat_alignment") or {}
        to = sample.get("tone") or {}
        rate = al.get("rate")
        aj_report.line(
            "sample",
            name=info.get("name"), duration_s=info.get("duration_s"),
            band=rh.get("band"), avg_shot_s=rh.get("avg_shot_s"), cuts=rh.get("cuts"),
            non_hard_cut_share=tr.get("non_hard_cut_share"),
            align_rate=("不可得" if rate is None else rate), tone=to.get("main"),
            tr_kinds=(0 if tr.get("effect_kind_count") is None else tr["effect_kind_count"]),
            bursts=int(tr.get("burst_pairs") or 0),
            values="脚本里 AJ_SAMPLE 零 token 有全部同款数值（同款要求逐条见需求期 "
                   "`aj_probe.py --sample-request` 的输出）；⭐ 转场是**组合项**（种类/第一刀/"
                   "最后一刀/连发）照 `AJ_SAMPLE['transitions']`，⛔ 别一种转场贯穿全文")
    except Exception as exc:                                   # noqa: BLE001
        aj_report.line("warn", value=f"sample-report-skipped={type(exc).__name__}: {exc}")


def _sample_top_action(detail) -> str:
    """⭐ §23.154（L3）：从偏离明细里挑**最该先改的那一件**（一句话，⛔ 不新造判据）。

    排序口径（全部取自明细自己写出来的数）：先看有没有**数量级**差距（`+xxx%` 的绝对值最大者），
    再看"段落结构/刀速"这类**结构性**的（改一处能同时带动别的项），最后按原顺序。
    ⛔ 拿不到数就返回空串（⛔ 不硬凑一句）。
    """
    best, best_key = "", None
    # ⛔ 2026-11-19 真机：① 的「偏差 +32%」即使**没判偏离**（等长样片只作参考）也会被这里
    #    当成“最该改的一件”⇒ 反过来催模型把 15s 拆得更碎。top action 只能从**真报了偏离**
    #    的行里选；没有就不给建议（与 `sample_deviation_flagged` 同一组判词）。
    cand = [ln for ln in (detail or [])
            if any(m in str(ln) for m in aj_checks.SAMPLE_DEV_MARKERS)]
    for ln in cand:
        s = str(ln)
        score = 0.0
        for m in re.finditer(r"([+-]?\d+(?:\.\d+)?)\s*%", s):
            try:
                score = max(score, abs(float(m.group(1))))
            except ValueError:
                continue
        # 结构性项优先（同一偏离幅度时，先改能带动其它项的）
        rank = 0 if ("段落结构" in s or "刀速" in s) else (1 if "转场" in s else 2)
        key = (rank, -score)
        if best_key is None or key < best_key:
            best, best_key = s, key
    if not best:
        return ""
    # 只回“那一件是什么 + 要改到哪”，不带工艺说明（明细行里已经有了）
    for sep in (" ⇒ ", "｜", "：", "，"):
        if sep in best:
            head, tail = best.split(sep, 1)
            return (head.replace("sample_deviation ", "")
                    + (" ⇒ " + tail.split("；")[0] if tail else ""))[:220]
    return best[:220]


_SAMPLE_REQUEST_RE = re.compile(r"样片|同款|照样|按样|参考.{0,6}片")


def _sample_requested(request: str) -> bool:
    """当前原话是否在要求“照样片/同款”——决定要不要发样片偏差警告。

    `facts.sample` 会持久化到后续轮次；不看当前原话会把样片警告带给无关任务。
    """
    return bool(_SAMPLE_REQUEST_RE.search(str(request or "")))


def _sample_warn(draft_json: Path, sample: "dict | None", genre: dict, flags: dict) -> None:
    """⭐ §23.116：成片 vs 样片画像的**偏差对比** + 与类型规约的冲突提示（**建议型**：只 warn）。

    ⛔ 不进 `problems`、不影响 rc —— 选材/节奏/调性是审美判断，判 FAIL 只会逼模型白跑
       （与 `_climax_warn` / `_material_advice_warn` 同一条理由）。
    ⛔ 没有画像 ⇒ 一个字都不说（常态）。
    ⛔ 当前原话没点名样片/同款 ⇒ 也不说（facts.sample 是持久的，别污染普通任务）。
    ⭐ 省上下文的取舍（每多一行都要在之后每一步重发）：**一项都不偏离**时只打摘要那一行；
       只要有一项偏离 ⇒ 把逐条明细全打出来（那时这些数字才是"报错即指令"）。
    """
    if not sample:
        return
    if not _sample_requested(str(flags.get("host_request") or flags.get("aj_request") or "")):
        return
    try:
        content = json.loads(draft_json.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return                                   # 没落盘这件事 assert_draft_saved 已经报过，不重复
    except Exception as exc:                                    # noqa: BLE001
        aj_report.line("warn", value=f"sample-deviation-unreadable={type(exc).__name__}")
        return
    facts_path = os.environ.get("AJ_FACTS", "")
    try:
        # 与类型规约的关系**必须说出来**（冲突不静默：一致 = 同向；冲突 = 以样片为准 + 说明）
        for msg in aj_checks.sample_genre_conflict(sample, (genre or {}).get("genre", ""),
                                                   _facts_materials(facts_path)):
            aj_report.line("warn", value=msg)
        # ⭐ §23.205：转场**组合项**（种类/第一刀/最后一刀/连发）的偏差对比（建议型，只报偏离）
        for msg in aj_checks.sample_transition_combo(content, sample):
            aj_report.line("warn", value=msg)
        lines = aj_checks.json_sample_deviation(
            content, sample, _facts_materials(facts_path), _draft_beats(content, facts_path),
            flags.get("tone_family", ""))
    except Exception as exc:                                    # noqa: BLE001
        aj_report.line("warn", value=f"sample-deviation-skipped={type(exc).__name__}: {exc}")
        return
    if not lines:
        return
    if aj_checks.sample_deviation_flagged(lines):
        # ⭐ §23.154（L3）：**偏差收敛** —— 摘要 1 行 ＋ 逐条明细最多 6 行 ＋ **一条**排序后的
        #    "最该改的那件事"。理由与 §23.116 同源（每多一行都要在之后每一步重发）；
        #    而"六项都偏"时模型最需要的不是六个数字，是**先改哪一个**。
        # ⚠️ 摘要那行**必须**照旧打（回归 `S7_样片偏差要报` 认它；它也是"这是偏差对比"的唯一标记）。
        aj_report.line("warn", value=lines[0])
        detail = lines[1:]
        for ln in detail[:SAMPLE_DEVIATION_MAX_LINES]:
            aj_report.line("warn", value=ln)
        if len(detail) > SAMPLE_DEVIATION_MAX_LINES:
            aj_report.line("warn", value=(
                f"sample_deviation 还有 {len(detail) - SAMPLE_DEVIATION_MAX_LINES} 项偏离没展开"
                f"（按偏离幅度排序 ⇒ 最该改的见下一条）"))
        top = _sample_top_action(detail)
        if top:
            aj_report.line("warn", value=f"sample_deviation ⭐ 本轮先改这一件：{top}")
    else:
        aj_report.line("warn", value=lines[0])
        aj_report.line("warn", value=(
            f"sample_deviation 其余 {len(lines) - 1} 项没有偏离（⛔ 本轮新拍审美阈值 0 条；"
            f"逐条数值要我展开就说一声）"))


def _local_material_id_warn(draft_json: Path) -> None:
    """守卫：落盘 JSON 里视频/图片素材的 `local_material_id` 必须非空（只 warn）。

    它是 `_patch_video_material_local_id()` 的**生效证据** —— 补丁静默失效时只有这条能说话。
    """
    try:
        content = json.loads(draft_json.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        # 草稿没落盘这件事 `assert_draft_saved` 已经 FAIL 得很清楚，这里不重复报。
        return
    except Exception as exc:                                    # noqa: BLE001
        aj_report.line("warn", value=f"local-material-id-unreadable={type(exc).__name__}")
        return
    for msg in aj_checks.json_local_material_ids(content):
        aj_report.line("warn", value=msg)


def main(argv: "list[str]") -> int:
    aj_env.fix_stdio_encoding()
    if len(argv) < 2:
        aj_report.fail("no-script-arg")
        return aj_report.EXIT_RUNNER_ERROR
    # ⭐ 2026-11-13 真机（3 用例轮，2/3 会话）：`--dry` 又被写在脚本路径前面 ⇒ 白跑一轮。
    #    2026-11-10 加过的「第一个参数必须是脚本」提示拦不住（通用 CLI 习惯）⇒ 改成**容忍**：
    #    先把 flag 摘出来，剩下的第一个参数当脚本路径。
    global _DRY, _BUILD
    raw_args = argv[1:]
    _BUILD = "--build" in raw_args
    _DRY = "--dry" in raw_args
    args = [a for a in raw_args if a not in ("--dry", "--build")]
    if not args and not _BUILD:
        print("用法：python aj_run.py <剪辑脚本.py> [--dry] ｜ python aj_run.py --build [--dry]")
        aj_report.fail("no-script-arg")
        return aj_report.EXIT_RUNNER_ERROR
    # ⭐ 2026-11-01 真机（口播轮 step 2）：模型第一步就跑了 `aj_run.py --help` 探 CLI ⇒
    #    旧实现把它当脚本路径 ⇒ `script-not-found path=--help` ⇒ 白跑一轮。用法一句话就够。
    if args and args[0] in ("-h", "--help", "/?"):
        print("用法：python aj_run.py <剪辑脚本.py> [--dry] ｜ python aj_run.py --build [--dry]")
        print("--build：按 aj-spec.json 直接生成草稿（模型不写 Python）。")
        print("--dry：干跑（检查全跑；save 落临时目录 ⇒ 正式草稿目录不落盘、不进失败计数）。")
        return 0
    script = ""
    if not _BUILD:
        if str(args[0]).startswith("-"):
            print("用法：python aj_run.py <剪辑脚本.py> [--dry] ｜ python aj_run.py --build [--dry]")
            aj_report.fail("script-not-found", path=args[0])
            return aj_report.EXIT_RUNNER_ERROR
        script = args[0]
        if not os.path.isfile(script):
            aj_report.fail("script-not-found", path=script)
            return aj_report.EXIT_RUNNER_ERROR

    try:
        import pyJianYingDraft  # noqa: F401
    except ImportError as exc:
        aj_report.fail("pyJianYingDraft-missing", detail=exc)
        return aj_report.EXIT_RUNNER_ERROR

    # 2026-10-19：调用方侧补齐 video 素材的 `local_material_id`（空串 + 素材在草稿外
    # ⇒ 剪映可能报「媒体丢失」）。必须在脚本创建素材**之前**装好 —— 它改的是类本身。
    _patch_video_material_local_id()

    # ⭐ §23.148：**在一切可能失败的事之前**先记一次运行 ✓（见 `_bump_run_no` 的注释）
    # ⛔ 干跑是排练：不计入本轮运行数、不写任何运行状态（设计 §3「不进失败计数」）。
    if not _DRY:
        _bump_run_no()
    if _DRY:
        aj_report.line("dry", value=(
            "干跑模式：脚本全跑、检查全跑，但 save 落临时目录 ⇒ 正式草稿目录**不落盘**、"
            "grade 历史 / 失败计数**都不写**。本轮结果只用来定位问题、改 spec（遗留脚本路径则改脚本），"
            "改对后**正式跑一遍**（不带 --dry）。"))
    # ⭐ #11：旧事实缺 `duration_s` ⇒ 一句换算口径（⛔ 不改事实、⛔ 不影响 rc）
    _facts_legacy_hint(os.environ.get("AJ_FACTS", ""))
    # ⭐ 2026-11-07（P2）：**S2 前移** —— 脚本运行之前判 spec（技术错误/用户明确要求 ⇒ rc=2）。
    #    ⛔ default 模式没有 spec 只 warn 继续（旧路径兼容）；custom 模式没 approved 不许跑脚本。
    spec = None
    _spec_err = ""
    _facts_path = os.environ.get("AJ_FACTS", "")
    if _facts_path:
        # 会话分析目录：事实缺了就先用共享事实播种（只认同一个素材夹；⛔ 不写错素材）
        _seeded = aj_env.seed_session_facts(_facts_path)
        if _seeded:
            aj_report.line("facts", value=f"seeded-from-shared {_seeded}")
        _spec_file = aj_checks.spec_path(_facts_path)
        if _spec_file and Path(_spec_file).is_file():
            spec, _spec_err = aj_checks.load_spec(_spec_file)
    if not _BUILD:                                  # 主路径只留结构校验：BGM 点名提示是内容层，
        _print_resource_lines(_facts_path)          # 且会把《片名》误当歌名（2026-11-21 真机）
    # ⭐ next54（#17）：工作模式**无条件自证** —— next39 起三次真机「custom 没生效」都判不出
    #    是「调用方没注入 / 文件没读到 / 执行器判错」⇒ 把 mode 与取值来源固定打一行（取证，⛔ 不影响 rc）。
    _mode, _mode_src = _spec_work_mode_detail(_facts_path)
    aj_report.line("mode", value=f"{_mode} source={_mode_src}")
    # ⭐ 2026-11-12 并发（一）：**运行前自证事实属于当前工作区**（会话 cwd = pwsh 默认 workdir）。
    #    事实全应用一份；别人的夹被后写 ⇒ 这里不挡的话，下面每个判据都在拿错素材算。
    if not _workspace_guard(_facts_path):
        return aj_report.EXIT_RUNNER_ERROR
    # ⭐ 2026-11-13 并发（二）：**同一个会话同时只允许一个运行**。分析目录按会话隔离后，
    #    两个会话可以在同一素材夹上并行（各自冻结档/计数/草稿名；草稿重名由库自动加版本号），
    #    但同一会话里并发跑两个脚本仍会互相污染本轮状态。
    _lock_folder = str((_facts_json(_facts_path) or {}).get("materials_dir") or "").strip() or os.getcwd()
    _run_lock, _lock_why = _acquire_run_lock(_facts_path, _lock_folder)
    if _run_lock is None and _lock_why:
        aj_report.line("warn", value=(
            f"run-locked 本会话已有一次运行在跑（{_lock_why}）⇒ 等它结束再跑；"
            "⛔ 并发写同一份冻结档/运行计数会让两边的判据互相污染"))
        aj_report.fail("run-locked")
        return aj_report.EXIT_RUNNER_ERROR
    if not _spec_gate(spec, _spec_err, _facts_path):
        return aj_report.EXIT_RUNNER_ERROR
    started = time.time()
    captured: list = []
    flags: dict = {}
    # 卡点对齐检查的门槛：脚本**确实引用了 AJ_BEATS**（= 自称在做卡点）才检查。
    beats: dict = (_bgm_beats(os.environ.get("AJ_FACTS", ""))
                   if (not _BUILD and _script_uses_beats(script)) else {})
    global _SPEED_REF_FIXED
    _SPEED_REF_FIXED = 0
    if _BUILD:
        if not isinstance(spec, dict):
            aj_report.fail("spec-missing", detail="--build 需要先写 aj-spec.json")
            return aj_report.EXIT_RUNNER_ERROR
        failure = _run_build(spec, _facts_json(_facts_path), _facts_path, captured)
        if failure is not None:
            _dry_cleanup(captured)
            return failure
        for folder, name, draft in captured:
            folder_path = str(getattr(folder, "folder_path", ""))
            aj_report.draft(name, folder_path)
            if not _DRY:
                _mark_generated(Path(folder_path) / name)
                _film_line(Path(folder_path) / name / "draft_content.json")
                _motion_line(Path(folder_path) / name / "draft_content.json")
        _dry_cleanup(captured)
        if not _DRY:
            aj_checks.note_success(_facts_path)
            aj_report.ok(stop="成片已交付：除非用户追加新要求，别再为优化重跑或读帧")
        else:
            aj_report.ok()
        return aj_report.EXIT_OK
    failure = _run_script(script, captured, flags)
    if failure is not None:
        _flush_speed_ref_count()
        # ⭐ 2026-11-02 真机（运动会 vlog 轮）：干跑里 create_draft 之后才崩（SegmentOverlap /
        #    AttributeError）⇒ 空壳草稿留在**真实**草稿目录、还把正式运行的名字顶到 _v3 ✗。
        #    崩溃路径此前直接 return，绕过了收尾的 `_dry_cleanup` ⇒ 这里补一次（函数内自带
        #    `not _DRY` 早退 + 只删本次捕获的名字 ⇒ 非干跑/正常路径都不会误删 ✓）。
        _dry_cleanup(captured)
        return failure
    _flush_speed_ref_count()

    problems: "list[str]" = []
    check_errors: "list[str]" = []
    checked_any = False
    # §5 分级器（2026-10-22）：脚本声明了 AJ_REQUEST/AJ_TARGET_SECONDS 之后，最终档才算得出来。
    # 打在**所有检查之前**：模型第一眼就看到这轮是 T0/T1/T2、允不允许读图、以及该照抄给用户的告知，
    # 也是 ③ 输出时长 binding 的同一个数值源（⛔ 不重复解析用户原话）。
    grade = _grade(flags)
    # 想法 1（2026-10-23，类型规约层）：**内容类型**（卡点混剪 / 旁白·口播）由调用方按「词表 +
    # 素材统计」判一次、整轮用同一份结论；判不出就 `genre=none` **走通用路径**（⛔ 不追问用户）。
    # 类型只驱动「节奏/结构」那两条 advisory（`json_genre_pacing` / `json_genre_silence`），
    # ⛔ 不参与 rc、不进 problems。
    genre = _genre(flags)
    # ⭐ §23.116：样片画像（事实新键 `sample`）—— 有就先把那一行打出来（含"同款数值在 AJ_SAMPLE"），
    #    然后草稿落盘后再做**偏差对比**（建议型）。⛔ 没有画像时两条都一个字不说。
    sample = _sample_facts()
    _sample_report(sample)
    # ⭐ §23.152：语音事实（事实新键 `speech`）—— 有识别结果就一行，⛔ 没有时一个字不说。
    _speech_report()

    if captured:
        checked_any = True
        for folder, name, draft in captured:
            folder_path = str(getattr(folder, "folder_path", ""))
            aj_report.draft(name, folder_path)
            # §23.107 归属标记**在落盘之后**再写一次（这才是权威时间戳）：`_replace_own_intermediate`
            #   要判"写完之后没人再存过" ⇒ 标记必须比 `draft_content.json` 新（save() 会刷新后者）。
            # ⛔ 干跑不落盘 ⇒ 不写标记、不打实体读数行（没有真实文件；读数/指纹都会误导）。
            if not _DRY:
                _mark_generated(Path(folder_path) / name)
                # ⭐ §23.128（F10）：**实体读数**（必须在这之后读 ✓ —— `save()` 刚刷新过 draft_content.json ✓）
                _film_line(Path(folder_path) / name / "draft_content.json")
                # ⭐ 2026-11-06：**实际素材名**（滤镜/特效/动画/转场）—— 收尾汇报照抄，⛔ 凭记忆改叫法 ✗
                _motion_line(Path(folder_path) / name / "draft_content.json")
            # ⚠️ 每个检查**单独** try/except：曾经是"整个循环一个 try"，于是一条检查
            #    崩溃（EffectSegment 没有 extra_material_refs）就 return rc=2，
            #    剩下的检查**全部不跑** —— 零长度这条安全检查被静默丢掉。
            for fn in aj_checks.ALL_CHECKS:
                try:
                    found = fn(draft)
                except Exception as exc:                        # noqa: BLE001
                    check_errors.append(f"{fn.__name__}={type(exc).__name__}: {exc}")
                    # 校验函数自己崩了 = runner 的锅，不能归因给模型脚本。
                    aj_report.check(fn.__name__, False, f"check-crashed={type(exc).__name__}: {exc}")
                    traceback.print_exc(file=sys.stderr)
                    continue
                aj_report.check(fn.__name__, not found, "; ".join(found))
                problems.extend(found)
            # §3 工作 4：干跑时下面所有**读落盘 JSON** 的判据（warn 助手 + binding 检查）
            #    都改读 `save` 改写到临时目录的那份 ⇒ 判据与正式跑**同源同口径**（⛔ 不读真实路径：
            #    干跑下它不存在 ⇒ 每条判据都会静默跳过，等于干跑白跑一半）。
            _json_path = (
                Path(_DRY_SAVED.get(id(draft)))
                if (_DRY and _DRY_SAVED.get(id(draft)))
                else (Path(folder_path) / name / "draft_content.json"))
            # §7.5 节奏-密度映射（2026-10-16 落地）：只 warn 不 FAIL
            _pacing_warn(_json_path, flags.get("allow_pacing", False))
            # 想法 1：类型×节奏（期望档 vs 实际档）＋口播「先删静音段」—— 都只 warn
            _genre_warn(_json_path, genre,
                        flags.get("allow_genre_pacing", False),
                        flags.get("allow_genre_silence", False),
                        os.environ.get("AJ_FACTS", ""))
            # ⭐ §23.153：口播切点 ＋ 字幕文案（只 warn；没有口播 ⇒ 安静）
            _speech_warn(_json_path,
                         os.environ.get("AJ_FACTS", ""),
                         flags.get("allow_speech_sync", False),
                         flags.get("allow_subtitle_sync", False))
            # §7.3 素材驱动规则（2026-10-16）：只 warn，不影响 rc
            _material_advice_warn(_json_path, os.environ.get("AJ_FACTS", ""))
            # ⭐ 2026-11-07（P2）：spec ↔ 成片（只报可计算项，⛔ 不改 rc）
            _spec_warn(_json_path, spec)
            # §7.1② 关系约束（2026-10-16）：声明了族才判
            _tone_warn(_json_path, flags.get("tone_family", ""))
            # §7.4 锚点原则（2026-10-16）
            _climax_warn(_json_path, os.environ.get("AJ_FACTS", ""))
            # ⭐ §23.116 想法 2 第 2 轮：照样片剪了没有（偏差对比 + 与类型规约的冲突）—— 只 warn
            _sample_warn(_json_path, sample, genre, flags)
            # 2026-10-19：`local_material_id` 补丁的生效守卫（只 warn）
            _local_material_id_warn(_json_path)
            # §5 工作 6：draft 质量画像（切点对齐率/镜头多样性/特效密度/文字分布）—— 建议型
            _quality_line(_json_path, beats, os.environ.get("AJ_FACTS", ""))
            # C：内存里正常 ≠ 落盘了。忘了 save() 时 rc=0 + value=ok，而磁盘上没有内容。
            # ⛔ 干跑：save 改写到临时目录 ⇒ 落盘断言没有意义；但**连 save() 都没调**这件事
            #    必须当场 FAIL（正式跑会挂 assert_draft_saved ⇒ 干跑就该把错一次性全报出来）。
            if _DRY:
                if _DRY_SAVED.get(id(draft)):
                    aj_report.check("assert_draft_saved", True, "skipped（dry 不落盘）")
                else:
                    aj_report.check("assert_draft_saved", False,
                                    "dry 里没有调用 save() ⇒ 正式跑必然 FAIL（脚本结尾补 draft.save()）")
                    problems.extend(["dry 里没有调用 save() ⇒ 正式跑必然 assert_draft_saved FAIL（补 draft.save()）"])
            else:
                try:
                    not_saved = aj_checks.check_draft_saved(folder_path, name, started - 1.0)
                except Exception as exc:                        # noqa: BLE001
                    check_errors.append(f"assert_draft_saved={type(exc).__name__}: {exc}")
                    aj_report.check("assert_draft_saved", False, f"check-crashed={type(exc).__name__}: {exc}")
                    traceback.print_exc(file=sys.stderr)
                else:
                    aj_report.check("assert_draft_saved", not not_saved, "; ".join(not_saved))
                    problems.extend(not_saved)
            # D：时间账 —— 主画面比成片短 ⇒ 片尾黑帧（2026-10-15 真机出现两次）。
            #    必须在**落盘之后**读 JSON 才能算，所以放在这里；读不到就不报（上面已经报过没落盘）。
            #    `_json_path` 在干跑下就是临时落盘的那份（见上面 §3 工作 4 注释）⇒ 同源。
            try:
                content = json.loads(_json_path.read_text(encoding="utf-8-sig"))
            except Exception:                                   # noqa: BLE001
                content = None
            if content is not None:
                try:
                    found = aj_checks.json_tail_gap(content, allow=flags.get("allow_tail_gap", False))
                except Exception as exc:                         # noqa: BLE001
                    check_errors.append(f"assert_time_budget={type(exc).__name__}: {exc}")
                    aj_report.check("assert_time_budget", False, f"check-crashed={type(exc).__name__}: {exc}")
                    traceback.print_exc(file=sys.stderr)
                else:
                    aj_report.check("assert_time_budget", not found, "; ".join(found))
                    problems.extend(found)
                # §8.4 画幅**跨族**：提示档（2026-11-20 用户裁决：有意跨族 / 画中画 / 留边都是创作选择）
                try:
                    _advisory("assert_aspect_clash", aj_checks.json_aspect_clash(
                        content, allow=flags.get("allow_aspect_mix", False)))
                except Exception as exc:                         # noqa: BLE001
                    aj_report.line("warn", value=(
                        f"advisory-crashed assert_aspect_clash={type(exc).__name__}: {exc}"))
            # E：卡点对齐 —— 提示档（2026-11-20 用户裁决：切点节奏归创作，合规不否决）
            # ⭐ 2026-11-02 真机：网格跟「草稿实际用的 BGM」走（`_draft_beats`）——
            #    用本机缓存歌时按那首歌判 ✓，用素材夹音乐时照旧 ✓（两者都没有 ⇒ 不查）。
            _facts_env = os.environ.get("AJ_FACTS", "")
            if content is not None and (beats or _bgm_songs(_facts_env)):
                try:
                    _advisory("assert_beat_sync", aj_checks.json_beat_sync(
                        content, _draft_beats(content, _facts_env),
                        allow=flags.get("allow_beat_sync", False)))
                except Exception as exc:                         # noqa: BLE001
                    aj_report.line("warn", value=(
                        f"advisory-crashed assert_beat_sync={type(exc).__name__}: {exc}"))
            # ── §8.2/§8.4 binding ② 输出时长 · ③ 音频与视频的长度关系（2026-10-22 新增）──
            # ② 输出时长 · ③ 音画等长 · 点名素材范围 —— 2026-11-20 起**全部只提示**：
            #    检查层只留语法/结构（悬空引用、空段、落盘、时间轴覆盖），内容/要求类不否决成片。
            if content is not None:
                _expect_s = (grade or {}).get("request", {}).get("target_seconds")
                # ⭐ §23.129（F14）：就地算（与兜底路径同一实现 ✓、与 `[AJ] materials` 那行同源 ✓）。
                _binding_req = flags.get("host_request") or flags.get("aj_request", "")
                _named = aj_checks.named_materials(
                    _binding_req,
                    _facts_materials(os.environ.get("AJ_FACTS", "")))
                _named_only = aj_checks.named_materials_only(_binding_req)
                for _cname, _cfn in (
                    ("assert_output_duration",
                     lambda: aj_checks.json_output_duration(
                         content, _expect_s, allow=flags.get("allow_duration_miss", False))),
                    ("assert_material_scope",
                     lambda: aj_checks.json_named_materials(
                         content, _named, only=_named_only,
                         allow=flags.get("allow_material_scope", False))),
                    ("assert_av_duration",
                     lambda: aj_checks.json_av_duration(
                         content, allow=flags.get("allow_av_gap", False))),
                ):
                    try:
                        _advisory(_cname, _cfn())
                    except Exception as exc:                     # noqa: BLE001
                        aj_report.line("warn", value=(
                            f"advisory-crashed {_cname}={type(exc).__name__}: {exc}"))
    else:
        # 钩子一个草稿都没捕获：可能库换了内部 API，也可能脚本绕开了
        # `DraftFolder.create_draft`（例如直接用 `ScriptFile`）。
        # 必须事后复核 —— 否则"没捕获到"会静默退化成"当作没问题"。
        aj_report.line("fallback", value="json-scan")
        for path in _recent_draft_json(started - 1.0):
            checked_any = True
            aj_report.draft(path.parent.name, str(path.parent))
            _film_line(path)                                # ⭐ §23.128（F10）：兜底路径也要实体读数 ✓
            _motion_line(path)                              # ⭐ 2026-11-06：兜底路径同样给实际素材名 ✓
            # ⚠️ 这条调用原来在 try/except **之外**：JSON 兜底函数一崩（真实草稿的
            #    `tracks` 是 list，不是 dict）就异常上抛，**连 [AJ] result 都不打印**。
            try:
                found, soft = _check_json(path, beats,
                                  flags.get("allow_tail_gap", False),
                                  flags.get("allow_beat_sync", False),
                                  (grade or {}).get("request", {}).get("target_seconds"),
                                  flags.get("allow_duration_miss", False),
                                  flags.get("allow_av_gap", False),
                                  flags.get("allow_aspect_mix", False),
                                  # ⭐ F14：兜底路径**就地算**（⛔ 不借外层局部变量 ✗ ——
                                  #    那会让这条路径 `UnboundLocalError` ✗，回归实测撞过 ✓）。
                                  aj_checks.named_materials(
                                      flags.get("host_request") or flags.get("aj_request", ""),
                                      _facts_materials(os.environ.get("AJ_FACTS", ""))),
                                  aj_checks.named_materials_only(
                                      flags.get("host_request") or flags.get("aj_request", "")),
                                  flags.get("allow_material_scope", False))
            except Exception as exc:                            # noqa: BLE001
                check_errors.append(f"json_checks={type(exc).__name__}: {exc}")
                aj_report.check("json_checks", False, f"check-crashed={type(exc).__name__}: {exc}")
                traceback.print_exc(file=sys.stderr)
                continue
            aj_report.check("json_checks", not found, "; ".join(found))
            problems.extend(found)
            for _msg in soft:
                aj_report.line("warn", value=f"{_msg}（提示，不判失败）")
            # §7.5 / §7.3：兜底路径也发一次（正常路径已发过的不会走到这里）
            _pacing_warn(path, flags.get("allow_pacing", False))
            _genre_warn(path, genre, flags.get("allow_genre_pacing", False),
                        flags.get("allow_genre_silence", False), os.environ.get("AJ_FACTS", ""))
            _speech_warn(path, os.environ.get("AJ_FACTS", ""),
                         flags.get("allow_speech_sync", False),
                         flags.get("allow_subtitle_sync", False))
            _material_advice_warn(path, os.environ.get("AJ_FACTS", ""))
            _tone_warn(path, flags.get("tone_family", ""))
            _climax_warn(path, os.environ.get("AJ_FACTS", ""))
            # ⭐ §23.116：兜底路径也发一次（正常路径已发过的不会走到这里）
            _sample_warn(path, sample, genre, flags)
            # ⭐ 2026-11-07（P2）：兜底路径同样对 spec 做 S5（只 warn）
            _spec_warn(path, spec)

    # §8.4 画幅绑定：2026-11-20 起全部走提示（画布是环境/构图选择，不是脚本结构错误）
    for msg in flags.get("canvas_advisories") or []:
        aj_report.line("warn", value=f"assert_binding {msg}（提示，不判失败）")
    # §7.1② 族名写错 ⇒ 自愈提示（不需要草稿，所以放在这里，两条路径都覆盖）
    unknown = aj_checks.tone_unknown_family(flags.get("tone_family", ""))
    if unknown:
        aj_report.line("warn", value=f"tone_unknown {unknown}")
    # §3 工作 4：干跑收尾 —— 删掉 create_draft 在真实草稿目录里建的空壳 + 临时目录。
    #    所有文件读取都已在上面的循环里完成，这里是**唯一**清理点（每条 return 前都会经过）。
    _dry_cleanup(captured)

    if not checked_any:
        aj_report.fail("no-draft-created")
        # 2026-10-31 真机（带字幕那轮）：模型写 `templates\_dump.py` 只想导出 AJ_FACTS，却用
        # aj_run 去跑 ⇒ 白跑一次、脚本还进了模板候选。纯数据脚本本来就没有草稿，必须先解释一句。
        aj_report.line("warn", value=(
            "no-draft-created-tip 如果这本就是**导出/探针脚本**（不调 create_draft），它必然报这个 "
            "⇒ 要看的注入数据请在**正式模板**里 dump 到 `$env:AJ_TMP`（或直接看注入的 AGENTS 摘要）；"
            "⛔ 别把探针脚本留在 templates/（`_` 开头的已不再推荐，但别的名字照样会被当成模板候选）"))
        return aj_report.EXIT_CHECK_FAILED
    # ⛔ 2026-10-19（外部评审第 1 条，实测确认）：这段原来排在 `if problems` **之后** ⇒ 只要同时存在
    #    真实问题，`check-crashed` **永远打不出来** ⇒ 模型只看到 `checks-failed`（读起来像"你的草稿错了"），
    #    于是去改一个可能根本没问题的脚本 —— 正是 D8 要消灭的**错归因**（而且检查崩了 = runner 的锅）。
    #    ⇒ 检查自身崩了必须**优先**说；真实问题降级成 warn 一并列出（两者都要让模型知道），rc 用 runner-error。
    if check_errors:
        aj_report.fail("check-crashed", count=len(check_errors), detail="; ".join(check_errors)[:300])
        for msg in problems:
            aj_report.line("warn", value=f"checks-failed（另，真实检查失败项）{msg}")
        return aj_report.EXIT_RUNNER_ERROR
    if problems:
        # ⭐ §23.158：检查失败也是"同一个错"，但签名按第一条问题算 ⇒ 原地打转同样会被点到。
        # ⛔ 干跑是排练：⛔ 不进失败计数（设计 §3「失败不污染 grade 历史」）。
        if not _DRY:
            _dbf = aj_checks.note_failure(os.environ.get("AJ_FACTS", ""), f"checks-failed: {problems[0]}")
            if _dbf.get("count", 0) >= aj_checks.RUN_STATE_DEBOUNCE_AT:
                aj_report.line("warn", value=aj_checks.debounce_note(_dbf["count"], problems[0]))
        aj_report.fail("checks-failed", count=len(problems))
        return aj_report.EXIT_CHECK_FAILED          # ⚠️ 草稿**保留**（可人工修，比丢弃好）
    _ok_kv = {"noop": _LAST_NOOP} if _LAST_NOOP >= 2 else {}
    if _DRY:
        # ⭐ 2026-11-13 真机（3 用例轮）：干跑里模型自己的脚本照常打印
        #    `[OK] 草稿 'X' 已生成 -> <真实草稿目录>`（模板语句），执行器若不纠正，
        #    模型会把干跑当成交付。这里钉一条**只属于执行器**的收尾行。
        aj_report.line("dry-draft", value=(
            "not-saved — 上面脚本打印的「已生成 / saved -> <草稿目录>」是模板语句："
            "干跑只写临时目录，正式草稿目录里**没有**这个草稿；确认无误后**不带 --dry** 再跑一次"))
    if not _DRY:
        # ⭐ next53：模型在 `value=ok` 之后又自我优化（读帧/再跑）实测多烧 1.1M ⇒
        #    把「已交付、别优化」钉在它必读的 result 行上（零 token、⛔ 不算规范）。
        _ok_kv["stop"] = "成片已交付：除非用户追加新要求，别再为优化重跑或读帧"
    aj_report.ok(**_ok_kv)
    # ⭐ §23.158：**成功就清零** ⇒ 防抖只惩罚"原地打转"，不惩罚正常迭代 ✓
    # ⛔ 干跑不算一次正式迭代（同上，⛔ 不写任何运行状态）。
    if not _DRY:
        aj_checks.note_success(os.environ.get("AJ_FACTS", ""))
    return aj_report.EXIT_OK


if __name__ == "__main__":
    # 解释器一致性：必须在 import pyJianYingDraft 之前 —— 否则错解释器会先抛
    # ImportError，把"调用方装依赖的解释器"这个信息彻底藏起来（见 aj_env 里的说明）。
    aj_env.ensure_host_interpreter([os.path.abspath(__file__)] + sys.argv[1:])
    raise SystemExit(main(sys.argv))
