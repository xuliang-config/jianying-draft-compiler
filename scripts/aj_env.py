"""环境固定：UTF-8 输出、解释器一致性、草稿目录解析、剪映 ffmpeg 动态定位。

从 `SKILL.md` 骨架搬迁而来（`resolve_draft_folder` 与编码固定两项**逻辑等价**）。

硬约束（见设计文档 §12 反范围）：
  · ffmpeg 定位**必须走注册表** —— 不得硬编码版本号，也不得 glob 递归
    （旧版本目录仍存在，递归会选错版本）
  · 抽帧尺寸**不得靠字节数反推**，必须用源宽高显式算出
"""
import configparser
import json
import os
import re
import subprocess
import sys

# 别在随包目录里留 __pycache__（verify-aj-lib.mjs 只许 6 个 .py）
sys.dont_write_bytecode = True
from pathlib import Path


def fix_stdio_encoding() -> None:
    """管道下把 stdout/stderr 固定成 UTF-8。

    工具端按 UTF-8 读；真人控制台 `isatty` 为真时保持原样，否则中文会糊成乱码。
    stderr 也必须管：`SystemExit` 的报错信息走的是 stderr。
    """
    if not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")
    if not sys.stderr.isatty():
        sys.stderr.reconfigure(encoding="utf-8")


def ensure_host_interpreter(argv: "list[str] | None" = None) -> None:
    """调用方钉住的解释器优先：不一致就把本脚本**交给它重跑**。

    调用方把"装依赖所用的那个 `sys.executable`"写进 `AJ_PYTHON`。而 agent 侧可能用
    PATH 上的裸 `python` 启动本脚本 —— 那**可能是另一个解释器** → 依赖装在 A、
    脚本跑在 B，报出来的是 `ImportError`，极难查（这正是 split environment）。
    放在**任何入口**都自愈，所以不依赖模型把命令写对。

    ⚠️ **为什么不用 `os.execv`（原设计）** —— 实测：本机 `os.execve` 切到
    `C:\\Windows\\py.exe` 时，**pwsh 管道下成功、而由 Python `subprocess` 建管道时
    稳定 `0xc0000005` 崩溃（3/3 复现）**。Windows 上 `os.exec*` 走 CRT `_wexecv`
    原地换映像，会留下非常规的启动信息/句柄状态，非纯 CRT 程序踩到就崩。
    崩溃比"不切换"危险得多，故改为**子进程 + 转发退出码**：
    stdio 由子进程继承（harness 的工具照样拿到全部输出），只需把 `rc` 原样传出去。

    递归有守卫：子进程带 `AJ_REEXEC=1`，即使切过去仍不一致也不再切。
    """
    if os.environ.get("AJ_REEXEC"):
        return                                   # 防重入：切过去仍不一致就不再切
    want = (os.environ.get("AJ_PYTHON") or "").strip()
    if not want or not os.path.isfile(want):
        return                                   # 未注入（非 AJ 环境）或路径失效 → 保持原样
    here = sys.executable or ""
    if here:
        try:
            if os.path.samefile(want, here):
                return
        except OSError:
            if os.path.normcase(os.path.abspath(want)) == os.path.normcase(os.path.abspath(here)):
                return
    argv = list(sys.argv if argv is None else argv)
    entry = os.path.abspath(argv[0]) if argv else ""
    if not entry:
        return
    print(f"[AJ] reexec interpreter was={here or '?'} now={want}")
    sys.stdout.flush()
    result = subprocess.run([want, entry] + argv[1:],
                            env=dict(os.environ, AJ_REEXEC="1"))
    raise SystemExit(result.returncode)


SESSION_DIR_NAME = "aj-sessions"


def _norm_dir(path) -> str:
    raw = str(path or "").strip()
    if not raw:
        return ""
    try:
        return os.path.normcase(os.path.realpath(raw)).rstrip("\\/")
    except Exception:                                       # noqa: BLE001
        return os.path.normcase(raw).rstrip("\\/")


def split_facts_home(facts_path="") -> "tuple[Path, Path]":
    """事实文件所在目录 → `(state_home, shared_home)`。

    `$DSH_HOME/aj-sessions/<会话 id>/aj-facts.json`（每个会话一份分析目录）⇒
    state = 会话目录、shared = `$DSH_HOME`；旧路径 / 手工临时目录 ⇒ 两者相同。

    ⛔ 为什么必须拆：方案/spec/冻结档/运行计数是**每个会话自己的**（并行会互相覆盖），
       而帧缓存/语音缓存/画像缓存/探针锁/历史表是**跨会话复用**的（重新识别一遍几十秒）。
    """
    raw = str(facts_path or os.environ.get("AJ_FACTS", "") or "").strip()
    if not raw:
        return Path(""), Path("")
    state = Path(raw).parent
    if state.parent.name == SESSION_DIR_NAME:
        return state, state.parent.parent
    return state, state


def shared_home(facts_path="") -> Path:
    """跨会话复用的根（`$DSH_HOME`）；事实不在会话目录里 ⇒ 就是事实所在目录。"""
    return split_facts_home(facts_path)[1]


def config_path(facts_path="") -> Path:
    """`aj-config.json`（界面设置，全应用一份）：会话目录里还没有 ⇒ 回落到 harness 根。"""
    state, shared = split_facts_home(facts_path)
    if not str(state):
        return Path("")
    near = state / "aj-config.json"
    if near.is_file() or not str(shared) or shared == state:
        return near
    alt = shared / "aj-config.json"
    return alt if alt.is_file() else near


def history_path(facts_path="") -> str:
    """`aj-grade-history.json`（"这类需求做过没"的历史）⇒ 恒在共享根（跨会话积累）。"""
    _state, shared = split_facts_home(facts_path)
    return str(shared / "aj-grade-history.json") if str(shared) else ""


def seed_session_facts(facts_path="", workspace="") -> str:
    """会话分析目录首次使用：从共享事实播种一份 `aj-facts.json`（**仅同一素材夹**）。

    规则（⛔ 宁可空着也不写错素材的事实）：
      · 只在事实路径位于 `$DSH_HOME/aj-sessions/<会话 id>/` 时生效；
      · 会话里**已有**事实 ⇒ 一个字节都不动（会话自己的重扫/样片/语音结果优先；
        素材变了由模型在该会话里跑 `aj_rescan` 刷新，与「事实是每个会话的快照」同口径）；
      · 会话里**没有**事实 ⇒ 共享事实的 `materials_dir` 必须等于**当前工作区**
        （`AJ_SESSION_WORKSPACE` 或 cwd）才复制；
      · 任何读写异常 ⇒ 静默返回（执行器后续会按"没有事实"给出明确提示）。
    返回被写入的路径（没写则空串）。
    """
    state, shared = split_facts_home(facts_path)
    if not str(state) or state == shared:
        return ""
    target = state / Path(str(facts_path)).name
    if target.exists():
        return ""
    source = shared / target.name
    if not source.is_file():
        return ""
    try:
        src = json.loads(source.read_text(encoding="utf-8-sig"))
    except Exception:                                       # noqa: BLE001
        return ""
    if not isinstance(src, dict):
        return ""
    src_dir = _norm_dir(src.get("materials_dir"))
    want = _norm_dir(workspace or os.environ.get("AJ_SESSION_WORKSPACE") or os.getcwd())
    if not src_dir or src_dir != want:
        return ""
    try:
        state.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".seed")
        tmp.write_bytes(source.read_bytes())
        os.replace(tmp, target)
        return str(target)
    except Exception:                                       # noqa: BLE001
        return ""


def draft_folder_or_empty() -> str:
    """草稿根目录；找不到返回空串（供调用方/runner 自行决定怎么报错）。"""
    override = (os.environ.get("AJ_DRAFT_ROOT") or "").strip()
    if override:
        return override if Path(override).is_dir() else ""
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    setting = local / "JianyingPro/User Data/Config/globalSetting"
    custom = ""
    if setting.is_file():
        for enc in ("utf-8-sig", "mbcs"):
            try:
                ini = configparser.ConfigParser(strict=False, interpolation=None)
                ini.read(setting, encoding=enc)
                if ini.has_section("General"):
                    for key in ("currentCustomDraftPath", "customDraftPath"):
                        custom = (ini.get("General", key, fallback="") or "").strip()
                        if custom:
                            break
                break
            except Exception:
                continue
    custom = custom.replace("\\\\", "\\")          # 剪映按 QSettings 写法双写反斜杠
    if custom:
        return custom if Path(custom).is_dir() else ""
    default = local / "JianyingPro/User Data/Projects/com.lveditor.draft"
    return str(default) if default.is_dir() else ""


def resolve_draft_folder() -> str:
    """草稿根目录：优先读剪映自己的设置，其次官方默认路径。

    ⚠️ 与 SKILL.md 骨架**逐行等价**，包括"找不到就响亮报错"这一点 ——
    静默返回 `""` 会让模型把草稿写进当前目录而毫无察觉。
    """
    override = (os.environ.get("AJ_DRAFT_ROOT") or "").strip()
    if override:
        if Path(override).is_dir():
            return override
        raise SystemExit(f"[ERROR] AJ_DRAFT_ROOT 指向的目录不存在：{override}")
    custom = draft_folder_or_empty()
    if custom:
        return custom
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    setting = local / "JianyingPro/User Data/Config/globalSetting"
    hint = ""
    if setting.is_file():
        try:
            ini = configparser.ConfigParser(strict=False, interpolation=None)
            ini.read(setting, encoding="utf-8-sig")
            if ini.has_section("General"):
                hint = (ini.get("General", "currentCustomDraftPath", fallback="") or "").strip()
        except Exception:
            hint = ""
    if hint:
        # ⚠️ 反斜杠替换必须在 f-string 之外算好：Python 3.11 的 f-string 表达式
        # 里不允许出现反斜杠字面量（会直接 SyntaxError）。
        shown = hint.replace("\\\\", "\\")
        raise SystemExit(
            f"[ERROR] draft-folder not found: {shown} "
            "—— 剪映设置里的草稿目录不存在，请让用户提供真实草稿路径"
        )
    raise SystemExit(
        "[ERROR] draft-folder not found —— 剪映默认草稿目录也不存在，请让用户提供真实草稿路径"
    )


def _has(key, name: str) -> bool:
    import winreg

    try:
        winreg.QueryValueEx(key, name)
        return True
    except OSError:
        return False


def _uninstall_root(uninstall_string: str) -> "Path | None":
    """从 `UninstallString` 取安装根目录。

    真实取值形如 `"C:\\Program Files\\JianyingPro\\Uninstall.exe"`，
    但也可能是无引号或带参数（`...\\uninst.exe /S`）—— 先按引号取，再退回按参数切分。
    """
    text = (uninstall_string or "").strip()
    match = re.match(r'^"([^"]+)"', text)
    if match:
        exe = match.group(1)
    else:
        exe = re.split(r"\s+/|\s+-", text)[0].strip('"')
    if not exe:
        return None
    return Path(exe).parent


def find_jianying_ffmpeg() -> "tuple[str | None, str]":
    """返回 `(ffmpeg 路径, 定位方式说明)`。完全由注册表驱动，无硬编码。"""
    import winreg

    roots = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    name_pattern = re.compile(r"剪映|Jianying", re.IGNORECASE)

    for hive, sub in roots:
        try:
            key = winreg.OpenKey(hive, sub)
        except OSError:
            continue
        for index in range(winreg.QueryInfoKey(key)[0]):
            try:
                with winreg.OpenKey(key, winreg.EnumKey(key, index)) as entry:
                    def q(name: str) -> str:
                        return winreg.QueryValueEx(entry, name)[0] if _has(entry, name) else ""

                    display = q("DisplayName")
                    if not display or not name_pattern.search(display):
                        continue
                    version, uninstall = q("DisplayVersion"), q("UninstallString")
                    if not uninstall:
                        continue
                    root = _uninstall_root(uninstall)
                    if root is None:
                        continue
                    if version:                                   # ① 版本精确命中
                        candidate = root / version / "ffmpeg.exe"
                        if candidate.is_file():
                            return str(candidate), f"registry:{display}@{version}"
                    best = None                                   # ② 根目录取最高版本
                    for child in (root.iterdir() if root.is_dir() else []):
                        exe = child / "ffmpeg.exe"
                        if child.is_dir() and exe.is_file():
                            numbers = tuple(int(x) for x in re.findall(r"\d+", child.name)[:4])
                            if best is None or numbers > best[0]:
                                best = (numbers, str(exe), child.name)
                    if best:
                        return best[1], f"registry-max:{best[2]}"
            except OSError:
                continue
    return None, "not-found"