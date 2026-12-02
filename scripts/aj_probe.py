#!/usr/bin/env python3
"""aj_probe.py —— 感知层探针（开工清单 §4.2 Step 2：L0 + 极简 L1）。

只做**能可靠落代码的**，复用 `aj_env`，不新增任何东西：

  L0   素材元数据：`VideoMaterial/AudioMaterial` → duration / width / height（实测 ~35 ms，零外部依赖）
  L1   画面统计：numpy 手写的 3x3 拉普拉斯方差（清晰度）+ 平均亮度（选段用）—— **不用 cv2**
  L1'' 节拍点：剪映自带 ffmpeg 解 PCM → numpy 包络/差分/阈值 → onset 时刻（秒）

依赖账（**0 MiB 新增**）：numpy/Pillow 是随包 wheel 的**传递依赖**进出（wheel 声明 imageio，
imageio 声明 numpy + pillow>=8.3.2），ffmpeg 用剪映自带的 ⇒ 任何装了 AJ 的机器都有。
但**上游哪天变了就会静默崩**，所以 numpy 缺失时这里**明确报错**（ProbeUnavailable），不静默跳过。

⛔ 硬约束（清单 §6，都是真踩过的）：
  · 抽帧尺寸**必须**用 L0 的宽高显式算出，**绝不能靠字节数反推**
    （曾把 320x180 误判成 320x2 —— "字节数能被 W*h*3 整除"先命中了 h=2 → 3x3 卷积直接崩）
  · **不要用 `ffprobe`**（本机不存在）；**不要用 `Configure.ini`** 定位剪映（`last_version` 为空）；
    **不要递归 glob 找 `ffmpeg.exe`**（旧版本目录 11.4.2.14459 还在）
    ⇒ 一律走 `aj_env.find_jianying_ffmpeg()`
  · `print` 里**不要用 emoji**（GBK 控制台 → UnicodeEncodeError）
  · 子进程一律 `CREATE_NO_WINDOW` ⇒ 即使调用方没有控制台，也**绝不会闪出窗口**

用法（CLI，验收用）：
    python aj_probe.py <素材目录或文件> [更多...] [--no-frames] [--json]
    python aj_probe.py --sample <成片.mp4> [--sample-json X.json] [--sample-text X.md]
        ⭐ §23.112（想法 2 第一轮）：**MP4 样片 → 手法画像**（只读；⛔ 不生成同款 ✗）
"""
import hashlib
import json
import math
import os
import random
import shutil
import string
import subprocess
import sys
import tempfile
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
import threading
import time

# 别在随包目录里留 __pycache__（verify-aj-lib.mjs 只许 6 个 .py）
sys.dont_write_bytecode = True
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aj_env  # noqa: E402
import aj_checks  # noqa: E402  ← §5 分级器（纯函数，零 IO；三个落点共用同一份实现）

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".flv", ".webm", ".m4v", ".wmv", ".mpg", ".mpeg", ".ts"}
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".wma"}
# ⛔ 2026-10-15 L7 实测：`still.png` 以前**根本不进素材清单**（事实里 count=11，全是视频+音频），
#    模型只好自己去列目录才发现 —— 图片是最常见的素材之一，漏掉它等于把活儿推给模型。
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}

# ⛔ 子进程绝不闪窗（本项目硬约束：运行期不许出现任何控制台窗口）
_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

# 清晰度在不同分辨率之间要可比 ⇒ 先按固定宽度降采样再算方差（否则大分辨率天然方差更大）
SHARPNESS_WIDTH = 320
BEAT_RATE = 22050
BEAT_FRAME = 512
BEAT_MAX_SECONDS = 120          # 只取前 120 s 音频，避免长素材把内存吃满
BEAT_DEDUP_SECONDS = 0.08       # 间隔 <80 ms 的 onset 视为同一拍（47 ms 内切两刀没有意义）
                                # ⚠️ 与开工清单记录的原始检出 [.255 .348 .557 .604 .673] 相比，
                                #    这里会少报 .604（它距 .557 只有 47 ms）——这是**有意**的去抖。


class ProbeUnavailable(RuntimeError):
    """探针能力不可用（缺 numpy / 缺剪映 ffmpeg）。**要明确报错，不许静默降级。**"""


def _numpy():
    try:
        import numpy  # noqa: PLC0415
    except Exception as exc:                                    # noqa: BLE001
        raise ProbeUnavailable(
            "numpy 不可用 —— 它是随包 wheel 的传递依赖（pyjianyingdraft -> imageio -> numpy），"
            f"缺它就说明环境坏了：{exc}"
        ) from exc
    return numpy


def jianying_ffmpeg() -> str:
    """剪映自带的 ffmpeg（走 aj_env 的注册表定位；绝不递归 glob）。"""
    path, reason = aj_env.find_jianying_ffmpeg()
    if not path:
        raise ProbeUnavailable(f"找不到剪映自带的 ffmpeg：{reason}")
    return path


def _run(cmd: "list[str]") -> bytes:
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=_NO_WINDOW)
    if proc.returncode != 0:
        raise ProbeUnavailable(f"命令失败 rc={proc.returncode}: {' '.join(cmd[:3])} … "
                               f"{proc.stderr.decode('utf-8', 'replace')[:200]}")
    return proc.stdout


# ── L0：素材元数据 ───────────────────────────────────────────────────────────

def probe_meta(path) -> dict:
    """L0：时长/宽高。pyJianYingDraft 自己解析，零外部依赖、~35 ms。

    ⛔ `VideoMaterial` **没有** `fps`、**没有** `has_audio` —— 这两项别在这里假装有。
    """
    from pyJianYingDraft import AudioMaterial, VideoMaterial   # noqa: PLC0415

    p = str(path)
    suffix = Path(p).suffix.lower()
    out = {"path": p, "name": Path(p).name,
           "kind": ("video" if suffix in VIDEO_EXT
                    else "image" if suffix in IMAGE_EXT else "audio")}
    if out["kind"] == "image":
        # 图片**没有真实时长**（`VideoMaterial` 对它算不出 duration）⇒ 入轨时必须手工给秒数。
        # 尺寸用 Pillow（它是随包 wheel 的传递依赖，任何装了 AJ 的机器都有）。
        out.update(duration=0, width=0, height=0, duration_s=0.0)
        try:
            from PIL import Image                                    # noqa: PLC0415
            with Image.open(p) as im:
                out.update(width=im.width, height=im.height)
        except Exception:                                            # noqa: BLE001
            pass
        return out
    if out["kind"] == "video":
        mat = VideoMaterial(p)
        out.update(duration=mat.duration, width=mat.width, height=mat.height)
    else:
        out.update(duration=AudioMaterial(p).duration)
    # ⭐ §23.111：**秒为单位的同伴字段**。`duration` 仍是**微秒**、一个字不动（既有判据、执行器、
    #    回归夹具全按微秒消费它）。
    # ⛔ 为什么必须有它（真机实测，档案 §23.110）：事实里"单位无处写明" ⇒ 模型把 `duration`
    #    当秒用 ⇒ 切片起点算成 2,500,000 s（其实是 2.5 s 的微秒数）⇒ `material_too_short`
    #    ⇒ 花了 **22 步**做"单位考古"。两个字段并排摆着，单位就从"要去别处查"变成"旁边就写着"：
    #    `duration`=微秒 ／ `duration_s`=秒，读哪个都不会错。
    # ⚠️ 图片的 `duration` 本来就是 0（没有真实时长）⇒ `duration_s` 如实 0.0，⛔ 不编造名义时长。
    out["duration_s"] = round(out.get("duration", 0) / 1_000_000, 3)
    return out


# ── L1：画面统计（numpy 手写，无 cv2） ───────────────────────────────────────

# ── §23.91 气质指标（亮度/清晰度/色调/帧差）的**取帧纪律**（2026-10-22 用户真值现场）──
# ⛔ 缺陷现场：`D:\materials\test.mp4`（13.7s / 1920x1080）画面内容只在 **6.0~7.75s**，其余是纯黑；
#    旧的「均匀 3 帧」落在 0 / 3.425 / 6.85s ⇒ 三个指标算出 0.0 / 0.0 / [0,0,0]，
#    而 V1 曲线（1 fps）明明显示 6~8s 在动 ⇒ 这是**指标失真**，不是素材没内容。
#    ⚠️ 还有第二层：本机 ffmpeg 构建下 `fps=1/<非整数 step>` 会**退化成重复第一帧** ——
#    实测 `fps=1/3.425` 的 4 个输出帧 checksum 全同、showinfo `mean:[16 128 128]`（纯黑 YUV）；
#    整数 step 的 `fps=1` / `fps=2` / `fps=1/3` 正常（6.85s 那一点本该命中亮帧却仍是黑的）。
#    机制未定论（⛔ 不发明解释），但它足以定下一条纪律：
#    **「三个指标全 0」要当成「抽样打偏」的告警，而不是「素材没内容」**。
# 修法：复用**已经算好的** V1 曲线挑「有内容」的帧（曲线只算一次 ⇒ 零额外解码），
#    近黑帧按阈值跳过；一旦发生替换就改用**输入 seek 定点抽帧**（确定性，不再经过 fps 滤镜）。
# ⛔ 边界纪律：图片 / 音频 / 极短片（< CURVE_APPEARANCE_MIN_SECONDS=3.0，§23.97）/ 曲线失败
#    ⇒ **原样走旧口径**，字段名与数值都不动。⛔ 一条素材的候选帧全都近黑 ⇒ 如实输出并标注，绝不编数字。
APPEARANCE_NEAR_BLACK = 3.0     # 曲线帧 luma 均值 < 此值 ⇒ 近黑（0~255 尺度）
APPEARANCE_TIME_TOL_S = 0.2     # 候选时刻靠得比它更近就只留一个（同一帧不抽两次）
APPEARANCE_DUP_TOL_S = 0.05     # §23.97：候选与**已用时刻**靠得比它更近 ⇒ 算同一帧、换下一个
                                # （0.05s ≈ 1.5 帧 @30fps；⛔ 别拿 0.2s 去比，见下方实测教训）


def appearance_times(dur_s, count=3, curve=None) -> "tuple[list[float], dict]":
    """气质指标该抽哪几个时刻 —— 返回 `(times, info)`（纯函数，可单测）。

    · **没有曲线 ⇒ 原样返回旧口径**（`0, step, 2*step…`，`step = dur/(count+1)`）：
      图片 / 短片 / 曲线失败 / 音频 走的都是这一支，⛔ 字段名与数值都不动。
    · 有曲线：曲线帧 luma 均值 < `APPEARANCE_NEAR_BLACK` 的**基线时刻**算「抽样打偏」，
      用内容候选顶上。候选有两个来源（都与曲线同源、零额外解码）：
        ① 运动量最高的落点 —— `motion[k]` 描述的是第 k→k+1 帧之间 ⇒ 落点取**后一帧**
           `(k+1)*step`（与 `_cuts` 同口径）；
        ② 曲线里**最亮**的帧 —— 静态亮画面没有帧差，只能靠亮度捞（否则永远进不了候选）。
      两个来源都要求**落点自身不近黑**，并按 `APPEARANCE_TIME_TOL_S` 去重、不许超过素材时长。
    · **所有候选都近黑 ⇒ 如实保留**（`near_black=True`）：整片黑场就是黑场。
    """
    step = max(float(dur_s or 0) / (count + 1), 0.1)
    base = [round(k * step, 3) for k in range(count)]
    info = {"times": list(base), "replaced": 0, "near_black": False,
            "source": "uniform", "candidates": []}
    motion, luma, cstep = None, None, 0.0
    if isinstance(curve, dict):
        motion, luma = curve.get("motion"), curve.get("luma_mean")
        cstep = float(curve.get("step_s") or 0.0)
    if motion is None or luma is None or cstep <= 0 or len(luma) == 0 or len(motion) == 0:
        return base, info                       # ⛔ 没有可用曲线 ⇒ 旧口径

    def curve_black(t):
        """时间点 t 是否算「近黑」。

        ⚠️ 曲线是 **1 秒一个点（阶跃函数）**：t 落在内容边界 ±0.5s 内时，就近取整可能把
        黑帧说成"有内容"（实测：合成素材内容从 6.0s 起，基线时刻 5.5 取整到第 6 帧 ⇒ 判成
        有内容，而定点抽出来的那一帧是纯黑）⇒ **floor 与 round 两帧都看**，只要有一帧近黑
        就当它近黑（宁可多替换一次，也不许把黑帧算进气质指标）。
        """
        i0 = int(min(max(math.floor(float(t) / cstep), 0), len(luma) - 1))
        i1 = int(min(max(math.floor(float(t) / cstep + 0.5), 0), len(luma) - 1))
        return float(luma[i0]) < APPEARANCE_NEAR_BLACK or float(luma[i1]) < APPEARANCE_NEAR_BLACK

    black = [t for t in base if curve_black(t)]
    if not black:
        return base, info                       # 旧口径本来就抽到内容 ⇒ 一个字都不改

    pool = []
    for k in sorted(range(len(motion)), key=lambda i: -float(motion[i])):
        if float(motion[k]) <= 0:
            break                               # 运动降序 ⇒ 后面全是 0，不必再看
        nxt = min(int(k) + 1, len(luma) - 1)
        if curve_black(nxt * cstep):
            continue                            # 落点自己是近黑 ⇒ 不算「有内容」的帧
        pool.append(round(nxt * cstep, 3))
    for k in sorted(range(len(luma)), key=lambda i: -float(luma[i])):
        if float(luma[k]) < APPEARANCE_NEAR_BLACK:
            break                               # 亮度降序 ⇒ 剩下的都近黑
        if curve_black(int(k) * cstep):
            continue
        pool.append(round(int(k) * cstep, 3))
    seen: "list[float]" = []
    for t in pool:
        if t > max(float(dur_s or 0) - 0.05, 0.0):
            continue
        if any(abs(t - u) < APPEARANCE_TIME_TOL_S for u in seen):
            continue
        seen.append(t)
    info["candidates"] = seen[:max(count, 4)]
    times = list(base)
    # ⛔ §23.97 实测教训（short4.mp4）：候选**不许与"已经要用的时刻"重合** —— 重合就是
    #    **同一帧抽两次**，后果是 ① 三个指标里仍夹着黑帧 ② 帧差里出现一个 0 间隔
    #    ⇒ `motion_per_s` 被**静默放大**（实测 61.96/s → 123.85/s，分母 `motion_gap_s`
    #    从 1.0 掉到 0.5）。短片（3~5s）的曲线分辨率粗、候选本来就少，最容易撞上。
    # ⚠️ 判"重合"必须用**小容差**（`APPEARANCE_DUP_TOL_S` ≈ 1.5 帧），⛔ 不能拿
    #    `APPEARANCE_TIME_TOL_S`(0.2s) 去比：我在 §23.97 第一版就是这么写的，实测**当场把
    #    `D:\materials\test.mp4` 弄坏了** —— 它的候选 7.0s 与保留时刻 6.85s 只差 0.15s，
    #    被误判成"同一帧"⇒ 黑帧 3.425s 又留回指标里（亮度 76.44 → 48.4）。0.15s ≈ 4.5 帧
    #    @30fps，那是**不同**的两帧，本来就该抽。
    used = [t for t in base if t not in black]
    for i, t in enumerate(base):
        if t not in black or not seen:
            continue
        nxt = next((c for c in seen
                    if all(abs(c - u) >= APPEARANCE_DUP_TOL_S for u in used)), None)
        if nxt is None:
            continue
        seen.remove(nxt)
        times[i] = nxt
        used.append(nxt)
        info["replaced"] += 1
    times.sort()                                # 帧差按「相邻抽样帧」算 ⇒ 顺序必须是时间序
    info["times"] = list(times)
    info["source"] = "seek" if info["replaced"] else "uniform"
    info["near_black"] = all(curve_black(t) for t in times)
    return times, info


def _uniform_frames_raw(path, dur_s, count) -> bytes:
    """旧口径抽帧（`fps=1/step`，一次 ffmpeg）—— 与 §23.91 之前**逐字节一致**。"""
    ffmpeg = jianying_ffmpeg()
    cmd = [ffmpeg, "-v", "error", "-i", str(path)]
    if dur_s > 1.0:
        step = max(dur_s / (count + 1), 0.1)
        cmd += ["-vf", f"fps=1/{step:.3f}"]
    cmd += ["-frames:v", str(count), "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
    return _run(cmd)


def _frames_at_times(path, times, width, height) -> bytes:
    """按**指定时刻**定点抽帧：每个时刻一次 `-ss <t> -i 素材`（输入 seek ⇒ 只解到该点）。

    ⛔ 不走 `fps` 滤镜（§23.91 的退化实测就是它）；⛔ 只抽 `len(times)` 帧、**不做整片高清
    解码**（1080p 单次实测 ~120ms，见 §23.91 的成本表）。抽不满一帧 ⇒ `ProbeUnavailable`
    ⇒ 调用方**回退旧口径**（宁可数值旧，也不许算出垃圾数）。
    """
    ffmpeg = jianying_ffmpeg()
    frame_bytes = width * height * 3
    out = bytearray()
    for t in times:
        raw = _run([ffmpeg, "-v", "error", "-ss", f"{max(float(t), 0.0):.3f}", "-i", str(path),
                    "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
        if len(raw) < frame_bytes:
            raise ProbeUnavailable(f"定点抽帧为空（t={t}s：期望 {frame_bytes} B，实际 {len(raw)} B）")
        out += raw[:frame_bytes]
    return bytes(out)


def probe_frames(path, width, height, count=3, duration_us=None, curve=None) -> dict:
    """抽若干帧并算出清晰度/亮度。**尺寸必须由 L0 给出**（width/height）。

    ffmpeg 不缩放，就按原生尺寸出 rawvideo rgb24 —— 于是每帧字节数 = width*height*3 是**已知**的，
    不需要（也绝不允许）靠字节数去反推尺寸。

    ⚠️ 2026-10-16：同一批已解码的 3 帧里顺手算 **帧差（运动，按间隔归一化）** 与 **色调(RGB)**
    —— 不多解码、不多一次 ffmpeg、不加依赖（不用 cv2）。v2 分支的摘要分级重写与本增量已合并。

    ⭐ §23.91：`curve` 是调用方**已经算好**的 V1 曲线（所以这里是零额外解码）。给了曲线、
       且它显示旧口径抽样打偏（抽到近黑帧）时，改用曲线挑的「有内容」时刻**定点抽帧**；
       ⛔ `curve=None`（图片 / 短片 / 曲线失败 / 音频）⇒ **逐字节走旧口径**（字段与数值都不动）。
       定点路径多出三个**审计字段**：`sample_times` / `sample_source` / `near_black`
       （只在曲线路径或近黑时出现；`motion_per_s` 的归一化间隔也随之换成**实际抽样间隔均值**）。
    """
    np = _numpy()
    dur_s = (duration_us or 0) / 1_000_000
    times, pick = appearance_times(dur_s, count, curve)
    note = None
    raw = b""
    if pick["source"] == "seek":
        try:
            raw = _frames_at_times(path, times, width, height)
        except ProbeUnavailable as exc:
            note = f"定点抽帧回退（{exc}）"
            pick = dict(pick, source="uniform", replaced=0)
            times = []
    if pick["source"] != "seek":
        raw = _uniform_frames_raw(path, dur_s, count)
        if not times:
            times = [round(max(dur_s / (count + 1), 0.1) * k, 3) for k in range(count)]

    frame_bytes = width * height * 3
    usable = len(raw) // frame_bytes
    if usable == 0:
        raise ProbeUnavailable(f"抽帧为空：期望每帧 {frame_bytes} B（{width}x{height}），实际 {len(raw)} B")
    if width < 8 or height < 8:
        raise ProbeUnavailable(f"尺寸不合理（{width}x{height}）—— L0 的宽高才是权威，别用字节数反推")
    if len(raw) % frame_bytes:
        raise ProbeUnavailable(f"抽帧字节数与 L0 尺寸不匹配（{width}x{height} 每帧应为 {frame_bytes} B，"
                               f"实际总计 {len(raw)} B）—— 尺寸来源被改坏了")

    sharp, bright, colors, smalls = [], [], [], []
    for i in range(usable):
        buf = np.frombuffer(raw[i * frame_bytes:(i + 1) * frame_bytes], dtype=np.uint8)
        img = buf.reshape((height, width, 3)).astype(np.int16)
        luma = img @ np.array([0.299, 0.587, 0.114])            # 亮度（Rec.601）
        bright.append(float(luma.mean()))
        colors.append([float(img[:, :, ch].mean()) for ch in range(3)])   # §7.3 色调（RGB 均值）
        # 按固定宽度降采样，让不同分辨率的清晰度可比
        step = max(width // SHARPNESS_WIDTH, 1)
        small = luma[::step, ::step]
        smalls.append(small)                                     # §7.3 帧差用同一批降采样像素
        lap = (4 * small[1:-1, 1:-1] - small[:-2, 1:-1] - small[2:, 1:-1]
               - small[1:-1, :-2] - small[1:-1, 2:])
        if lap.size == 0:
            raise ProbeUnavailable(f"降采样后不足 3x3（{small.shape}）—— 尺寸或 step 不对")
        value = float(lap.var())
        if not np.isfinite(value):
            raise ProbeUnavailable(f"清晰度算出了非有限值（{value}）—— 尺寸/像素格式不匹配")
        sharp.append(value)
    # 帧差：相邻抽样帧的平均绝对差（0~255 量纲）。3 帧按 fps=1/step 均匀分散抽
    # （6s 片子 ⇒ 约 1.5s/3.0s/4.5s）⇒ 这个数就是「这段时间里画面动了多少」。
    motion = [float(np.abs(a - b).mean()) for a, b in zip(smalls, smalls[1:])]
    color = [round(float(c), 1) for c in np.mean(colors, axis=0).tolist()] if colors else []
    # ⚠️ 帧差**必须按抽帧间隔归一化**才跨片可比：3 帧是按 fps=1/step 抽的，step = 时长/4
    #    ⇒ 60s 的片子间隔 15s、6s 的间隔 1.5s ⇒ 原始帧差直接被时长带跑（2026-10-16 实测：
    #    long.mp4 原始 8.70 看着比 s2.mp4 的 23.62 低不了多少，归一化后是 0.58/s vs 18.9/s）。
    # ⭐ §23.91：定点路径的间隔**不再是** dur/(count+1) ⇒ 用**实际抽样间隔的均值**，
    #    并把用到的间隔照旧写进 `motion_gap_s`（消费侧能复核这个数是怎么来的）。
    if pick["source"] == "seek" and len(times) > 1:
        gaps = [b - a for a, b in zip(times, times[1:])]
        gap = (sum(gaps) / len(gaps)) if gaps else None
    else:
        gap = max(dur_s / (count + 1), 0.1) if dur_s > 1.0 else None
    out = {
        "frames": usable,
        "scale_step": max(width // SHARPNESS_WIDTH, 1),
        "sharpness": round(sum(sharp) / len(sharp), 2),
        "sharpness_all": [round(v, 2) for v in sharp],
        "brightness": round(sum(bright) / len(bright), 2),
        "motion": round(sum(motion) / len(motion), 2) if motion else None,
        "motion_all": [round(v, 2) for v in motion],
        "motion_gap_s": round(gap, 3) if gap else None,
        "motion_per_s": round(sum(motion) / len(motion) / gap, 2) if motion and gap else None,
        # ── §23.58 高光片段的**前后缓冲**（2026-10-18 用户实测要求）─────────────────
        # 用户原话：直接拿高光时段去切，**切入切出都非常生硬**，必须在高光前后各留一段
        #   "视觉缓冲"，长度**按素材实际情况**定。
        # ⇒ 这里按**运动强度**给一个建议值（运动越剧烈，观众越需要时间跟上 ⇒ 缓冲越大）：
        #    ≥8/s（探针自己的高运动阈值）⇒ 0.7s；3–8/s ⇒ 0.5s；<3/s（平稳）⇒ 0.3s。
        #    糊片（清晰度低）不好判"哪里是高光"，也偏大一点给 0.5s。
        "pad_s": _pad_seconds(
            round(sum(motion) / len(motion) / gap, 2) if motion and gap else None,
            round(sum(sharp) / len(sharp), 2),
        ),
        "color": color,
    }
    # ── §23.91 审计字段（只在这两种情况出现，其余路径的产出**逐字节不变**）──────
    if pick["source"] == "seek" or pick["near_black"]:
        out["sample_times"] = [round(float(t), 2) for t in times]
        out["sample_source"] = "seek-curve" if pick["source"] == "seek" else "uniform"
        out["near_black"] = bool(pick["near_black"])
    # ⚠️ 抽出来的帧**实际**还是近黑（曲线是 1 秒一个点，落点可能压在内容边界上）⇒ 如实标注，
    #    ⛔ 不改数、也不假装成功（这是残余风险，留给报告与后续增量）。
    black_frames = [b for b in bright if b < APPEARANCE_NEAR_BLACK]
    if pick["source"] == "seek" and black_frames:
        note = ((note + "；") if note else "") + \
            f"定点抽帧里有 {len(black_frames)}/{len(bright)} 帧仍近黑（曲线 1 秒一点，落点可能压在内容边界上）"
    if note:
        out["sample_note"] = note
    return out


def _pad_seconds(motion_per_s, sharpness) -> float:
    """高光片段前后各留多少秒缓冲（§23.58）。按**素材运动强度**给，糊片偏保守。"""
    if motion_per_s is None:
        return 0.5                       # 测不出运动 ⇒ 给个中庸值，不猜
    if motion_per_s >= 8.0:
        return 0.7                       # 剧烈运动：切太紧会"看不过来"
    if motion_per_s >= 3.0:
        return 0.5
    return 0.3                           # 平稳画面：0.3s 就够缓冲


# ── V0：静音段（方案 §2）─────────────────────────────────────────────────────
# 阈值 = 包络 p10 被夹在 [−40dBFS, −35dBFS] 之间；低于阈值的连续 run ≥ 0.4 s 记一段，
# 首尾各让 0.1 s 保护垫（避免切词）。
SILENCE_MIN_SECONDS = 0.4
SILENCE_PAD_SECONDS = 0.1
SILENCE_FLOOR_DBFS = -40.0       # 地板：安静到这一档以下一定算静音（10**(-40/20) = 0.01）
# ⚠️ 与方案 §2.2 **字面式**的差异（实测定案，2026-10-21）：
#    方案写的是 `low = env < max(10**(-40/20), percentile(env,10))`，p10 **不设上限**
#    ⇒ 实测 `loud.mp4`（恒定 440Hz 正弦，音量偏大）的 p10 = −11.7 dBFS
#    ⇒ 阈值被抬到 −11.7 dBFS ⇒ 「凡比 −11.7dB 轻的段都算静音」⇒ 环境声/换气/轻音乐
#       会被误判成静音，而"删静音"是**真删内容**的动作 ⇒ 假阳性的代价很大。
#    ⇒ 这里给 p10 项加 **−35 dBFS 上限**：p10 只能在 [−40, −35] dB 之间微调阈值，
#       保留"按素材自适应"的意图，但不允许它把静音门槛抬到 −12dB 这种高度。
SILENCE_CEIL_DBFS = -35.0


def _rms_envelope(pcm, frame=BEAT_FRAME):
    """RMS 包络（分帧）——节拍与静音段**共用同一份**，不多解码、不多算一次。"""
    np = _numpy()
    frames = pcm.size // frame
    return np.sqrt((pcm[:frames * frame].reshape(frames, frame) ** 2).mean(axis=1))


def silence_segments(env, frame_seconds, min_s=SILENCE_MIN_SECONDS, pad=SILENCE_PAD_SECONDS):
    """静音段 `[[start_s, end_s], ...]`（纯 numpy，可单测；方案 §2.2 原式 + 上述上限保护）。

    · 游程 ≥ `min_s` 才算一段；首尾各让 `pad` 秒 —— 语音起止处本来就有静音尾巴，
      直接按包络边界切会把字头/字尾削掉。
    · 让完保护垫后长度 ≤ 0 的段**直接丢掉**（绝不产出零长度段）。
    """
    np = _numpy()
    if env.size == 0 or frame_seconds <= 0:
        return []
    floor = 10 ** (SILENCE_FLOOR_DBFS / 20)
    ceil_ = 10 ** (SILENCE_CEIL_DBFS / 20)
    threshold = max(floor, min(float(np.percentile(env, 10)), ceil_))
    low = env < threshold
    min_frames = max(1, int(math.ceil(min_s / frame_seconds)))
    out = []
    i, n = 0, int(low.size)
    while i < n:
        if not low[i]:
            i += 1
            continue
        j = i
        while j + 1 < n and low[j + 1]:
            j += 1
        if (j - i + 1) >= min_frames:
            start = i * frame_seconds + pad
            stop = (j + 1) * frame_seconds - pad
            if stop - start > 0:
                out.append([round(start, 2), round(stop, 2)])
        i = j + 1
    return out


def silence_field(env, frame_seconds, rms) -> dict:
    """V0 的产出：`{"silence_segments": [...]}`，或**只给 note**（方案 §2.4 纪律）。

    ⛔ **近乎全程静音**（复用现有 `_is_silent` 的 RMS 口径，`SILENT_RMS` 在文件下方定义）
       **不列举**：列一个覆盖全片的"静音段"没有任何决策价值，只会把摘要刷屏；
       字段缺席本身就是「这条素材没有可删的废话段」这一事实陈述。
    """
    if rms is not None and float(rms) < SILENT_RMS:
        return {"note": "近乎全程静音（_is_silent 的 RMS 口径）：不逐段列举静音段"}
    segs = silence_segments(env, frame_seconds)
    return {"silence_segments": segs} if segs else {}


# ── V1：视觉锚点曲线 + 视频高光窗口（方案 §3）────────────────────────────────
CURVE_W, CURVE_H = 160, 90          # 固定输出画幅 ⇒ 每帧字节数**已知**：160*90*3 = 43,200 B
CURVE_MAX_FRAMES = 180              # 帧数封顶 ⇒ 感知耗时上限可控（与 BEAT_MAX_SECONDS 同思想）
CURVE_MIN_SECONDS = 5.0             # 公开 `visual` 事实（高光/切点/pad_s）的闸门：< 5s 不发布
# ⭐ 2026-10-22（§23.97）：**气质指标取帧纪律**用**另一条更低的闸门** —— 缺陷现场是 3~5s 的
#   黑头黑尾素材：它们短于上面这条闸门 ⇒ 没有曲线 ⇒ `appearance_times` 走旧均匀口径 ⇒
#   气质指标（亮度/清晰度/色调）照样被黑帧打偏（`D:\materials\test.mp4` 同族缺陷，只是更短）。
#   需求侧写的是「< 3s 回退」（1 fps 曲线在 3s 以下的短片上点太少、是降级），5.0 比它**更严** ⇒ 修成 3.0。
#   ⛔ 两条闸门**分开**的原因：公开 `visual` 的判据已被用户验收（不许扩到短片去冒噪声风险），
#      而"抽哪几帧算气质指标"本来就有独立纪律（§23.91）。⇒ 短片只借曲线**选时刻**，不发布高光。
CURVE_APPEARANCE_MIN_SECONDS = 3.0  # 气质取帧纪律的闸门（< 3s ⇒ 原样走旧均匀口径，含图片/音频）
# ⭐ 同上：**短片**还要把曲线采得更密 —— 1 s 分辨率对 3~5s 素材太粗（实测 short4.mp4 的曲线
#   只有 1 个可用候选 ⇒ `appearance_times` 只能把同一个时刻抽两次，黑帧留下、帧差出现 0 间隔）。
#   ⛔ 只作用于"短片只借曲线选时刻"这条支路：公开 `visual` 的 `step_s/motion_curve/highlights`
#      仍然只用 `CURVE_MIN_STEP_S=1.0` 那条已验收的口径。
CURVE_MIN_STEP_S = 1.0              # 公开曲线的步长下限（方案 §3.2 的 1 fps）
CURVE_APPEARANCE_STEP_S = 0.5       # 短片（3~5s）只服务气质取帧时的步长下限（= 2 fps）
CURVE_MAX_POINTS = 180              # 体积护栏：> 180 点按 2 s 分桶存均值
HIGHLIGHT_MOTION = 8.0              # 绝对档：复用 `_pad_seconds` 的"剧烈"阈值
# ⚠️ 与方案 §3.3 **字面式**的差异（实测定案，2026-10-21）：方案只写了 `motion_curve ≥ 8`，
#    但实测 `long.mp4`（均匀运动素材）在 1 fps 下**每一帧都 ≥8** ⇒ 规则退化成一个覆盖全片的
#    "高光" —— 一个等于整条的窗口等于没有窗口。⇒ 叠加**相对档**：还必须超过全片中位数的 1.3 倍。
#    效果：均匀运动的素材**诚实地给出「无运动型高光」**（方案 §3.3 保守性约束：字段缺席 = 事实），
#    而不是给出"整条都是高光"。
HIGHLIGHT_RELATIVE = 1.3
HIGHLIGHT_MIN_SECONDS = 1.2
HIGHLIGHT_MERGE_S = 0.6
HIGHLIGHT_TOP = 3
CUT_MIN_ABS = 25.0                  # 切点绝对下限（0~255 luma 尺度）
# ⚠️ 同理：方案写的是 `> max(25, 5×滚动中位数)`。5× 在均匀运动素材上永不触发
#    （实测 long.mp4 中位数≈8 ⇒ 门槛 40，而全片最大才 11.7）⇒ 一个切点都找不到。
#    改成**局部对比**：邻域（±2 s）**下四分位**的 2.5 倍与绝对下限取大。
#    · 用**下四分位**而不是中位数：尖峰常常紧挨着一段高运动（高光段）——中位数会把整段高运动
#      算进基线 ⇒ 门槛反而高过尖峰本身（回归用例 V1_高光窗口 当场抓到：合成曲线里
#      尖峰 40 挨着 5 个 20 ⇒ 中位数 20 ⇒ 门槛 max(25, 50)=50 > 40，切点**漏报**）。
#      下四分位描述的是"本地安静时的量级"，这才是尖峰该比的对象。
#    · 邻域取 ±2 s 而不是 ±5 s：1 fps 时 ±5 s 已经是"半条短片"，那不叫局部。
CUT_LOCAL_FACTOR = 2.5
CUT_LOCAL_WINDOW_S = 2.0
SNAP_TOLERANCE_S = 1.0              # 窗口边界往 cuts_s 吸附的最大距离（见 _snap_to_cuts）


def curve_step(dur_s, min_step=CURVE_MIN_STEP_S) -> float:
    """曲线采样步长：`max(min_step, dur/180)`（方案 §3.2；默认 `min_step=1.0` ⇒ 公开口径不变）。

    ⭐ §23.97：`min_step` 只被**短片的气质取帧**那条支路调低（0.5 s = 2 fps）——
       公开的 `visual`（`motion_curve` / `step_s` / `highlights` / `cuts_s`）永远走 1.0 那条，
       ⛔ 不许因为"更密更好"就把公开口径一起改掉（那是用户已验收的判定输入）。
    """
    return max(float(min_step), float(dur_s or 0) / CURVE_MAX_FRAMES)


def check_curve_bytes(raw_len: int, frame_bytes: int = CURVE_W * CURVE_H * 3) -> int:
    """曲线抽帧的**尺寸守卫**（沿用 L145-153 那套纪律）⇒ 返回可用帧数。

    ⛔ 字节数**必须**整除 `160*90*3 = 43,200`（固定画幅 ⇒ 每帧字节数已知、可校验）。
       不符 ⇒ `ProbeUnavailable` ⇒ 走现有 notes 机制、素材级隔离，**绝不静默算出垃圾数**
       （历史教训：曾把 320x180 误判成 320x2 —— "字节数能被 W×h×3 整除"先命中了 h=2，
       3x3 卷积直接崩）。抽成独立函数是为了**能被回归用例直接打到**（守卫不许只是注释）。
    """
    usable = raw_len // frame_bytes
    if usable < 2:
        raise ProbeUnavailable(f"曲线抽帧不足 2 帧（每帧 {frame_bytes} B，实际 {raw_len} B）——"
                               f"算不出帧差")
    if raw_len % frame_bytes:
        raise ProbeUnavailable(f"曲线字节数与固定画幅不匹配（{CURVE_W}x{CURVE_H} 每帧应为 "
                               f"{frame_bytes} B，实际总计 {raw_len} B）—— 画幅来源被改坏了")
    return usable


def curve_from_bytes(raw: bytes, step: float, ms: int = 0) -> dict:
    """曲线抽帧原始字节 → V1 曲线 dict（帧差 + 每帧 luma 均值）。

    ⭐ §23.208：三合一解码里曲线那一路与 `probe_curve` 单趟**共用这一份消费代码**
       （⛔ 两处各自解析就会悄悄跑出两套口径 —— 同 `check_curve_bytes` 纪律）。
    """
    np = _numpy()
    frame_bytes = CURVE_W * CURVE_H * 3
    usable = check_curve_bytes(len(raw), frame_bytes)      # ⛔ 尺寸守卫（见 check_curve_bytes）
    stack = np.frombuffer(raw, dtype=np.uint8).reshape(
        usable, CURVE_H, CURVE_W, 3).astype(np.float32)
    luma = stack @ np.array([0.299, 0.587, 0.114], dtype=np.float32)     # (n, H, W)
    motion = np.abs(np.diff(luma, axis=0)).mean(axis=(1, 2)) / step      # 每秒运动量（0~255）
    return {
        "motion": motion,
        "luma_mean": luma.mean(axis=(1, 2)),        # §23.91：每帧亮度（近黑判据的数据源）
        "step_s": step,
        "frames": int(usable),
        "ms": ms,
    }


def probe_curve(path, duration_us=None, min_step=CURVE_MIN_STEP_S) -> dict:
    """V1 的**原始曲线**（内部入口）：一次定步长 / 160x90 的 ffmpeg ⇒ 帧差 + 每帧 luma 均值。

    ⭐ §23.91：`luma_mean` 是**顺手**算出来的（`luma` 本来就在内存里，一行 numpy）——
       气质指标的取帧纪律（`appearance_times`）要靠它判「近黑」，于是曲线现在有**两个**消费方，
       而 ffmpeg pass 仍然只有一次（⛔ 零额外解码；pp 出的数组不落盘、不进 facts）。
    ⭐ §23.97：`min_step` 默认 1.0（= 今天的命令，⛔ 逐字节不变）；短片的气质取帧传 0.5 ——
       此时把 `fps` 写成**倒数**（`fps=2.000`）而不是 `fps=1/0.500`：§23.91 实测过
       `fps=1/<非整数 step>` 会退化成重复第一帧，而整数 fps 是实测正常的形态。
    """
    ffmpeg = jianying_ffmpeg()
    dur_s = (duration_us or 0) / 1_000_000
    step = curve_step(dur_s, min_step)
    rate = f"1/{step:.3f}" if step >= 1.0 else f"{1.0 / step:.3f}"
    cmd = [ffmpeg, "-v", "error", "-i", str(path),
           "-vf", (f"fps={rate},scale={CURVE_W}:{CURVE_H}:force_original_aspect_ratio=decrease,"
                   f"pad={CURVE_W}:{CURVE_H}:(ow-iw)/2:(oh-ih)/2"),
           "-frames:v", str(CURVE_MAX_FRAMES), "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
    started = time.time()
    raw = _run(cmd)
    ms = int((time.time() - started) * 1000)
    return curve_from_bytes(raw, step, ms)         # ⭐ §23.208：与三合一解码共用同一份消费代码


def visual_from_curve(curve) -> dict:
    """把原始曲线变成公开的 `visual` 事实 —— **motion 系键与数值与旧 `probe_visual` 逐字节一致**。

    ⭐ §23.97：**新增** `luma_curve`（逐帧亮度均值，与 `motion_curve` 同量化/同步长）——
       `probe_curve` 为了 §23.91 的"近黑"判据**本来就算过**每帧 luma（L522 `luma_mean`），
       所以这是**零额外解码**的顺手导出：设计文档 §7.4 把"高潮点来源"写成「运动/**亮度**时序
       曲线的峰值」，而此前事实里**只有运动曲线** ⇒ 提示面（SKILL §2.13b「运动/亮度最强处」）
       是一句**没有数据支撑的空头承诺**。⛔ 纯附加键：`highlights`/`cuts_s`/`pad_s` 的判据
       与数值一个字都没动（视觉高光仍**只**由运动曲线决定）。
    """
    motion, step = curve["motion"], float(curve["step_s"])
    cuts = _cuts(motion, step)
    highlights, pad_top = _highlight_windows(motion, step, cuts)
    luma = curve.get("luma_mean")
    return {
        "motion_curve": _quantize_curve(motion, step),
        "luma_curve": _quantize_curve(luma, step) if luma is not None else [],   # §23.97（零解码）
        "highlights": highlights,
        "cuts_s": cuts,
        "pad_s": pad_top,             # 由**高光窗口内**的局部运动算来的缓冲（无高光则 None）
        "step_s": round(step, 3),     # 归一化审计用：step>1 时曲线已按 step 折算
        "frames": int(curve["frames"]),  # 实际抽到的帧数（≤ CURVE_MAX_FRAMES）
        "points": int(motion.size),
        "ms": curve["ms"],
    }


def probe_visual(path, duration_us=None) -> dict:
    """V1：一次 ffmpeg 采 1 fps 曲线（160x90 rgb24）→ 帧差 → 高光窗口 / 切点。

    ⛔ **尺寸守卫沿用 L145-153 那套纪律**：字节数必须整除 `160*90*3 = 43,200`，
       不符 ⇒ `ProbeUnavailable` ⇒ 走现有 notes 机制、素材级隔离，绝不静默算出垃圾数。
    ⛔ 与 3 帧统计（亮度/清晰度）**仍然分成两次 ffmpeg**：3 帧统计刻意取原生分辨率降采样
       （`SHARPNESS_WIDTH=320`），曲线必须固定 160x90 才跨片可比 —— 合并成一次会悄悄改掉
       已有 `sharpness/brightness` 的数值（那是摘要与 aj_checks 的既有判据输入）。
       ⭐ §23.91：曲线现在**额外**告诉统计「哪几帧有内容」（只借**时刻**，不改数值口径）。
    ⚠️ 帧差取 **luma**（不是 RGB 均值）：方案要求 `motion_curve` 与 `motion_per_s` **同标尺**，
       而 `motion_per_s` 就是 luma 帧差/间隔（见 probe_frames 的实测注释）。
    ⚠️ 帧差**按 step 归一化**（除以 step，得到"每秒运动量"）：与 `motion_per_s` 的做法一致，
       这样 step 被放大到 2 s 的长素材与 1 s 的短素材**同标尺**（阈值 8 才可比）。
       未归一化时每点变成"2 秒内的运动量"，语义会静默漂移 —— 这正是本项目"判据不许
       悄悄变味"的纪律。归一化对周期性内容只是近似（本机素材全部 step=1.0，不受影响）。
    """
    return visual_from_curve(probe_curve(path, duration_us))


def _quantize_curve(motion, step, max_points=CURVE_MAX_POINTS) -> "list[float]":
    """曲线的体积护栏：量化到 1 位小数；> `max_points` 点按 **2 s 分桶**存均值。

    ⚠️ 有 `CURVE_MAX_FRAMES=180` 封顶时最多 179 点 ⇒ 分桶分支正常打不到；
       它是护栏（将来帧数上限若被调大，事实体积不会跟着爆）。
    """
    np = _numpy()
    if motion.size == 0:
        return []
    if motion.size <= max_points:
        return [round(float(v), 1) for v in motion]
    # ⚠️ 分桶粒度取「≈2 s」与「保证点数 ≤ max_points」两者的**较大者**：只按 2 s 分桶
    #    不保证达标（实测：400 点、step=1.0 ⇒ 2 s 一桶 = 200 点，仍 > 180）——
    #    护栏必须**真的**兜住，否则它就只是一句注释（回归用例 V1_高光窗口 当场抓到）。
    bucket = max(int(round(2.0 / max(step, 1e-6))),
                 int(math.ceil(motion.size / max_points)))
    out = []
    for i in range(0, int(motion.size), bucket):
        out.append(round(float(motion[i:i + bucket].mean()), 1))
    return out


def _snap_to_cuts(start: float, stop: float, cuts, tol=SNAP_TOLERANCE_S):
    """窗口边界往最近的 `cuts_s` 吸附（与 `_climax_window` 往鼓点吸附同构）。

    ⚠️ `_climax_window` 的吸附是**不限距离**的（音乐上最近的鼓点就是最自然的边界）；
       这里的曲线是**采样**出来的、可能稀疏（长素材 step 大），不限距离会让一个 1.2 s 的窗口
       被拉出去十几秒 ⇒ 加 `tol` 上限：只有落在 `tol` 秒内的切点才吸。这是**放宽**不是收紧。
    """
    if not cuts:
        return start, stop
    near_start = [c for c in cuts if abs(c - start) <= tol]
    near_stop = [c for c in cuts if abs(c - stop) <= tol]
    new_start = min(near_start, key=lambda c: abs(c - start)) if near_start else start
    new_stop = min(near_stop, key=lambda c: abs(c - stop)) if near_stop else stop
    if new_stop <= new_start:        # 吸附后窗口反了 ⇒ 放弃吸附，保留原窗口
        return start, stop
    return new_start, new_stop


def _cuts(motion, step, times=None) -> "list[float]":
    """单帧尖峰 = 镜头切点（秒）。

    判据（两条同时成立）：`motion[k] > max(25, 2.5 × 邻域(±2s)下四分位)` **且**它是**局部极大**
    （比左右邻都大/不小）—— 后者避免同一个尖峰被连着报好几次（尖峰常跨 1~2 个采样点）。
    时刻取**后一帧**（`(k+1)*step`）：帧差 motion[k] 描述的就是"帧 k 到帧 k+1 之间切了一刀"。
    ⭐ §23.208：`times` = 变步长帧时刻表（自适应粗看时传）⇒ 邻域按**秒**量、时刻取 `times[k+1]`；
       `times=None` ⇒ 逐字节走 uniform 老口径（⛔ 老路径一个字不改）。
    """
    np = _numpy()
    n = int(motion.size)
    if n == 0:
        return []
    if times is None:
        half = max(1, int(math.ceil(CUT_LOCAL_WINDOW_S / max(step, 1e-6))))
    out = []
    for k in range(n):
        if times is None:
            lo, hi = max(0, k - half), min(n, k + half + 1)
        else:
            t_k = times[k + 1] if k + 1 < n else times[-1]      # motion[k] 的时刻 = 帧 k+1
            lo = int(np.searchsorted(times, t_k - CUT_LOCAL_WINDOW_S))
            hi = int(np.searchsorted(times, t_k + CUT_LOCAL_WINDOW_S, side="right"))
            lo, hi = max(0, lo - 1), min(n, hi + 1)
        threshold = max(CUT_MIN_ABS, CUT_LOCAL_FACTOR * float(np.percentile(motion[lo:hi], 25)))
        if motion[k] <= threshold:
            continue
        left = float(motion[k - 1]) if k > 0 else -1.0
        right = float(motion[k + 1]) if k + 1 < n else -1.0
        if motion[k] >= left and motion[k] > right:
            out.append(round(times[k + 1], 2) if times is not None else round((k + 1) * step, 2))
    return out


def _highlight_windows(motion, step, cuts) -> "tuple[list, float | None]":
    """高光窗口（视频版 `climax_window`）：返回 `(highlights, 顶部窗口的 pad_s)`。

    规则（方案 §3.3 + 上述相对档修正）：
      ① 游程：`motion ≥ max(8, 中位数×1.3)` 持续 ≥ 1.2 s；
      ② 间隔 < 0.6 s 的相邻段合并；
      ③ 按「超阈值面积 × 峰值」取 top 3；
      ④ 每个窗口两端各加 `pad`（由**窗口内局部运动**走 `_pad_seconds` 同一分档函数），
         再把边界往 `cuts_s` 吸附。
    ⛔ `highlights` 可以为空（均匀/平稳素材）—— **这不是失败**，字段缺席即"无运动型高光"，
       绝不发明"平稳也算高光"的补偿（方案 §3.3 保守性约束）。
    """
    np = _numpy()
    n = int(motion.size)
    if n == 0:
        return [], None
    threshold = max(HIGHLIGHT_MOTION, float(np.median(motion)) * HIGHLIGHT_RELATIVE)
    min_run = max(2, int(math.ceil(HIGHLIGHT_MIN_SECONDS / max(step, 1e-6))))
    runs, k = [], 0
    while k < n:
        if motion[k] < threshold:
            k += 1
            continue
        j = k
        while j + 1 < n and motion[j + 1] >= threshold:
            j += 1
        runs.append([k, j])
        k = j + 1
    merged: "list[list[int]]" = []
    for run in runs:
        if merged and (run[0] - merged[-1][1] - 1) * step < HIGHLIGHT_MERGE_S:
            merged[-1][1] = run[1]
        else:
            merged.append(list(run))
    scored = []
    for i0, i1 in merged:
        if (i1 - i0 + 1) < min_run:
            continue
        seg = motion[i0:i1 + 1]
        area = float((seg - threshold).clip(min=0).sum()) * step      # 超阈值面积（×秒）
        scored.append((area * float(seg.max()), i0, i1))
    scored.sort(key=lambda t: -t[0])
    windows = []
    for score, i0, i1 in scored[:HIGHLIGHT_TOP]:
        local = float(motion[max(0, i0 - 1):min(n, i1 + 2)].mean())   # 窗口内（含边界邻近）
        pad = _pad_seconds(local, None)                                # 走同一分档函数
        start, stop = _snap_to_cuts(max(0.0, i0 * step - pad), (i1 + 1) * step + pad, cuts)
        windows.append({"start": round(start, 2), "end": round(stop, 2),
                        "peak": round(float(motion[i0:i1 + 1].max()), 2),
                        "motion": round(local, 2), "pad_s": pad, "score": round(score, 2)})
    windows.sort(key=lambda w: w["start"])
    top_pad = max(windows, key=lambda w: w["score"])["pad_s"] if windows else None
    return windows, top_pad


# ── V2：关键帧看图（方案 §4）────────────────────────────────────────────────
KEYFRAME_MAX = 4
KEYFRAME_WIDTH = 640
KEYFRAME_QUALITY = 5             # mjpeg 的 -q:v（1~31，越小越好）≈ libjpeg 质量 70
KEYFRAME_MIN_GAP_S = 0.5         # 两个抽帧时刻太近就只留一个（省一次 ffmpeg）
FRAME_CACHE_NAME = "_cache.json"       # 指纹 marker（§23.90）：放在 `aj-frames/<素材名>/` 里（不是帧）
FRAME_DIR_NAME = "aj-frames"           # 帧目录名（相对**同一个 home**，见 `frames_root`）
FRAMES_AT_DIR_NAME = "aj-frames-at"    # ⭐ §23.125 点播帧目录（**与 aj-frames 分开** ✗ 不污染感知产物 ✓）


def harness_home(facts_path="") -> Path:
    """⭐ **唯一的 home 推导**：facts / history / freeze **全部**从它派生。

    会话分析目录（`<DSH_HOME>/aj-sessions/<会话 id>/`）里的事实 ⇒ 返回**会话目录**
    （方案/spec/冻结/计数都是每个会话自己的）；跨会话复用的缓存/锁/历史走 `cache_home`。

    锚点优先级（⛔ 只有这一处算 home，别处一律调用它 —— 两处各自算就是死链的根因）：
      ① 显式传进来的 `facts_path`（调用方/执行器**确实**在用的那个事实文件）；
      ② `$AJ_FACTS`（调用方在 `launchHarness` **之前**就设好的同一个变量 ⇒ 所有子进程都继承）；
      ③ `$DSH_HOME`（手工/终端跑的兜底）；
      ④ 都没有 ⇒ 方案 §4.3 的字面路径（这条路**没有事实文件**，不可能产生死链）。

    ⛔ 2026-10-22 真机缺陷（档案 §23.101）：帧目录原来**只**看 `$DSH_HOME`，取不到就退回
       `%APPDATA%\\jianying-draft-compiler\\harness\\aj-frames` —— 那是一份**遗留回退**；
       而事实/历史/冻结是按 `--facts` / `$AJ_FACTS`（= 本应用自己的 home）派生的 ⇒
       **一个事实文件引用了另一个 home 下的帧**：注入当时恰好可达（所以真机那次 `read_image` 成功），
       换 home / 被清理之后全部变成死链，模型拿着一串不存在的路径去 `read_image`。
    """
    for raw in (facts_path, os.environ.get("AJ_FACTS", "")):
        raw = (raw or "").strip()
        if raw:
            return Path(raw).parent
    home = os.environ.get("DSH_HOME", "").strip()
    if home:
        return Path(home)
    appdata = os.environ.get("APPDATA", "").strip() or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "jianying-draft-compiler"


def cache_home(facts_path="") -> Path:
    """**跨会话复用**的产物根（帧/语音/画像缓存、探针锁、历史表）。

    事实在 `$DSH_HOME/aj-sessions/<会话 id>/` 时，缓存仍写 `$DSH_HOME`（否则每个会话
    各识别一遍语音、各抽一遍帧）；旧路径/临时目录 ⇒ 与 `harness_home` 相同。
    """
    home = harness_home(facts_path)
    if home.parent.name == aj_env.SESSION_DIR_NAME:
        return home.parent.parent
    return home


def frames_root(facts_path="") -> Path:
    """关键帧目录 = `<共享 home>/aj-frames` —— 与 `aj-facts.json` / `aj-grade-history.json` /
    `aj-grade-freeze.json` **同一个 base**（方案 §4.3 的位置，只是 home 必须同源）。

    ⛔ 不新建第二套约定，也不往用户素材目录里写东西。
    """
    return cache_home(facts_path) / FRAME_DIR_NAME


PROBE_LOCK_STALE_S = 900.0      # 锁超过这么久 + 持锁进程已不在 ⇒ 当残留清理


def probe_lock_path(targets, facts_path="") -> Path:
    """⭐ 同一个素材夹的**探针互斥锁**路径（与事实/帧**同一个 home**）。

    ⛔ 2026-10-22 真机缺陷（档案 §23.101）：调用方启动时会**同时**起两个探针
       （启动期 `runPerceptionStage` + 工作区守卫的 1s tick，两者都在
       `perceptionStageInner` 里 `await depsReady` 之后才写去重标记 ⇒ 竞态），
       它们对**同一个 home** 的同一批素材目录同时"先清后抽"（§23.89 的"⛔ 不许新帧与旧帧混放"），
       结果互相清掉对方刚写的帧：真机那次 facts 里 4 个素材写着
       `关键帧跳过（OSError: 重抽前清不掉本素材目录里的 1 个旧文件…）`、
       另外 2 条路径在 facts 写完之后就已经不在盘上（`silent.mp4\\0.00.jpg` / `vertical.mp4\\0.00.jpg`）。
       ⇒ 判据：同一个素材夹同一时刻**只允许一个探针**抽帧；后来的直接跳过（事实由前一个写）。
    """
    key = "|".join(sorted(str(Path(t).resolve()) for t in targets))
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
    return frames_root(facts_path).parent / f"aj-probe-{digest}.lock"


def _pid_alive(pid: int) -> bool:
    """持锁进程还在不在（⛔ 不用 `os.kill(pid, 0)` —— Windows 上那个会**真的杀进程**）。"""
    if pid <= 0 or sys.platform != "win32":
        return True
    try:
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             creationflags=_NO_WINDOW, timeout=20)
        return str(pid) in (out.stdout or b"").decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return True


def _lock_rm(lock: Path) -> bool:
    """删锁：`unlink` 之后**重新扫盘**复核；本机对某些文件 `unlink` 静默失效（§23.90 同一机制）⇒
    再换个执行者 `cmd /c del /f /q` 删一次（⛔ 判据始终是磁盘，不是返回值）。"""
    try:
        lock.unlink()
    except OSError:
        pass
    if lock.exists():
        _windows_del([lock])
    return not lock.exists()


def acquire_probe_lock(targets, facts_path="") -> "tuple[Path | None, str]":
    """拿锁：成功 ⇒ `(锁路径, "")`；别人正拿着 ⇒ `(None, 说明)`。⛔ 残留锁（超时 + 进程已死）自动清。"""
    lock = probe_lock_path(targets, facts_path)
    lock.parent.mkdir(parents=True, exist_ok=True)
    for attempt in (0, 1):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            other, why = "", ""
            try:
                text = lock.read_text(encoding="utf-8", errors="replace").strip().splitlines()
                other = (text[0] if text else "").strip()
            except OSError:
                pass
            age = time.time() - lock.stat().st_mtime if lock.exists() else 0.0
            dead = other.isdigit() and not _pid_alive(int(other))
            if attempt == 0 and (dead or age > PROBE_LOCK_STALE_S):
                why = f"（残留锁：pid={other or '?'} 存活={not dead} 年龄={age:.0f}s ⇒ 清掉重试）"
                if _lock_rm(lock):
                    continue
                why += "（⛔ 残留锁删不掉，本机透明加密驱动会让 unlink 静默失效）"
            return None, f"pid={other or '?'}{why} 年龄={age:.0f}s"
        except OSError:
            return lock, ""       # ⛔ 锁机制本身不可用 ⇒ **不挡主流程**（宁可偶尔并发，不能永远不抽帧）
        try:
            os.write(fd, f"{os.getpid()}\n{time.strftime('%Y-%m-%dT%H:%M:%S')}\n".encode("utf-8"))
        finally:
            os.close(fd)
        return lock, ""
    return None, "残留锁清不掉"


def release_probe_lock(lock: "Path | None") -> None:
    """放锁（⛔ 只删自己的那个文件；删不掉也无所谓 —— 下次按残留锁规则清）。"""
    if lock:
        _lock_rm(lock)


def _frames_left(root: Path) -> "list[Path]":
    """扫盘列出 root 下**真实存在**的帧文件（⛔ 权威判据是磁盘，不是 unlink 的返回值）。"""
    try:
        return [p for p in root.rglob("*") if p.is_file()]
    except OSError:
        return []


def _windows_del(paths: "list[Path]") -> None:
    """兜底删除：本机实测 Python 的 `unlink` **删不掉剪映 ffmpeg 产出的**文件。

    ⛔ §23.90 现场复核（三个口径一致）：`AJ_PROBE` 抽出来的帧放在
       `%APPDATA%\\jianying-draft-compiler\\harness\\aj-frames\\<素材>\\*.jpg`，`os.unlink` **不抛异常**、
       `os.path.exists()` 照旧 True，`cmd dir /a` 与 `[IO.File]::Exists` 也都确认文件**还在**
       —— 而同一条路径 `cmd /c del /f /q` **一次就删净**（删后 .NET 复核 False）。
       推断与透明加密驱动（火绒 + TsdEncryptMF）的进程白名单有关；机制未明，⛔ 不发明解释。
    ⇒ 只做「换个执行者再删一次」：⛔ 不改名让路、⛔ 不截断；删没删掉仍由**重新扫盘**判定
       （调用方 `_delete_pass` 会再扫一遍，仍有残留才抛异常）。
    """
    if sys.platform != "win32" or not paths:
        return
    for p in paths:
        try:
            subprocess.run(["cmd", "/c", "del", "/f", "/q", str(p)],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=_NO_WINDOW)
        except OSError:
            pass


def _delete_pass(root: Path) -> int:
    """把 root 下的帧文件 + 空目录删一遍，返回**扫盘复核后仍在**的文件数。

    ⛔ 只删，不做任何「让路 / 截断」的替代动作：删不掉就让调用方显性看见
    （`clear_frames` 抛异常、`purge_stale_dirs` 记 note）。返回值**来自重新扫盘**，
    不是 `unlink` 的返回值。

    ⭐ §23.90：Python `unlink` 删不掉的文件（实测就是**剪映 ffmpeg 产物**）改由 `cmd /c del /f /q`
       再删一次（`_windows_del`）——⛔ 这不是「让路」，是**真删**；删完照样重新扫盘复核。
    """
    for p in sorted(_frames_left(root), key=lambda q: len(q.parts), reverse=True):   # 深的先删
        try:
            p.unlink()
        except OSError:
            pass
    left = _frames_left(root)
    if left:                                    # Python 删不掉的，换个执行者再删一次（仍以扫盘为准）
        _windows_del(left)
    for d in sorted((q for q in root.rglob("*") if q.is_dir()),
                    key=lambda q: len(q.parts), reverse=True):                       # 空目录顺手删
        try:
            d.rmdir()
        except OSError:
            pass
    return len(_frames_left(root))


def clear_frames(retries: int = 2, wait: float = 0.15, facts_path: str = "") -> int:
    """清空关键帧目录（**缓存语义**：每次感知 run 前清一次，防陈旧帧被当成当前素材）。

    ⚠️ `facts_path` 决定清**哪一个** home 下的帧（与事实文件同源）—— 手工重置请显式给它，
       否则按 `$AJ_FACTS` / `$DSH_HOME` 推导（见 `harness_home`）。

    返回本轮清掉的**帧文件数**；目录不存在 ⇒ 0；**清不干净就抛异常**（让 `probe()` 记 note）。
    ⭐ §23.90：指纹 marker（`_cache.json`）也在清理范围内 ⇒ 清空即**作废缓存**（下次必然重抽）。

    ⛔ 2026-10-21 本轮实测抓到过这里两个真缺陷（都是 V2 自检才暴露的）：
       ① 原实现 `shutil.rmtree(root, ignore_errors=True)` 在本机**一直静默失败**
          （`ignore_errors` 吞掉了 `OSError[WinError 145] 目录不是空的`），
          `aj-frames/` 于是同时躺着上一轮 14 个素材的帧，而 `probe()` 的 try/except
          因为"没抛异常"永远不记 note ⇒ **陈旧帧会冒充当前素材**，正是 V2 要消灭的错。
       ② 曾经据①又加了一层兜底：「删不掉就整目录**改名让路** `aj-frames.stale<时间戳>`」。
          ⛔ 该前提**已被父 agent 严格证伪**（2026-10-21）：直接用 Python `os.unlink` 删
          **ffmpeg 产出的原件** `.jpg`，unlink **不抛异常**、删后立即 `exists()=False`、
          2 s 后仍 `False` ⇒ **删除正常工作、问题不复现**；而兜底每次生效都会在 harness
          下留一个 `.stale*` 目录（实测囤了 **23 个** + `aj-frames/` 里 **31 个**残留帧）
          ⇒ **本段兜底已整段删除**，历史遗留由 `purge_stale_dirs()` 一次性还清。
          教训（存档 §23.89）：**为不复现的问题加防御，代价会转移到运行时**。

    新契约（**只留「扫盘复核」这条有价值的守卫**）：逐个 `os.unlink` → **重新扫盘复核**
    （⛔ 绝不信 unlink 的返回值）→ 有残留就**再删一次** → 仍残留 ⇒ **抛异常**让 `probe()`
    记 note（让问题显性化）；⛔ 不改名让路、⛔ 不截断、⛔ 不留 `.stale*`。

    顺带覆盖「旧素材目录」：`_frames_left` 是**递归**扫盘 ⇒ 上一轮别的素材留在
    `aj-frames/<旧素材名>/` 里的帧与本素材的帧**一起**被清掉 —— 这正是原 bug 的现场
    （旧素材 14 个 / 43 帧冒充新素材），所以清理口径必须是**整棵树**，不是只清当前素材目录。
    """
    root = frames_root(facts_path)
    if not root.is_dir():
        return 0
    removed, last = 0, None
    for attempt in range(max(1, retries)):
        before = _frames_left(root)
        if not before:
            break
        left = _delete_pass(root)                  # ⛔ 返回值是**重新扫盘**的结果，不是 unlink 的
        removed += max(0, len(before) - left)
        if not left:
            try:
                root.rmdir()
            except OSError:
                pass
            return removed
        last = OSError(f"删除后仍有 {left} 个帧文件")
        time.sleep(wait * (attempt + 1))           # 占用/拦截可能是短暂的：等一等再扫
    left = _frames_left(root)
    if left:                                       # ⛔ 不再「改名让路」：那只是把代价推给下一次 run
        raise OSError(f"关键帧目录清理失败：重试 {max(1, retries)} 次（每次删完都重新扫盘）后仍有 "
                      f"{len(left)} 个陈旧帧（最后一次错误：{last}）——"
                      f"⚠️ 本轮抽的帧会与陈旧帧同处一个目录，请人工检查 {root}；首个残留 = {left[0]}")
    return removed


def purge_stale_dirs(facts_path: str = "") -> "tuple[int, list[str]]":
    """把历史遗留的 `aj-frames.stale*` 目录**真删掉**（每次感知 run 开始时调一次）。

    ⛔ 这些目录是被删掉的「改名让路」兜底留下的**垃圾**（本机实测 23 个、各带一堆帧文件），
       而新契约的 `clear_frames` **不会再产生它们** ⇒ 这里只负责**还债**，不是新增一层防御。
       删不动 ⇒ **跳过并记 note**（⛔ 不再改名、⛔ 不截断 —— 截断只把「删不掉」伪装成成功，
       目录项照样留在盘上）。

    返回 `(真正删掉的目录数, 失败说明列表)`；失败说明由 `probe()` 记进 notes。
    """
    root = frames_root(facts_path)
    parent = root.parent
    try:
        stales = sorted((p for p in parent.glob(f"{root.name}.stale*") if p.is_dir()), reverse=True)
    except OSError:
        return 0, []
    done, failed = 0, []
    for old in stales:
        try:
            shutil.rmtree(old)                     # 能一次删掉最好
        except OSError:
            pass
        if old.exists():
            _delete_pass(old)                      # 删不动就逐个真删（仍然不改名、不截断）
            try:
                old.rmdir()
            except OSError:
                pass
        if old.exists():
            failed.append(f"{old.name}（残留 {len(_frames_left(old))} 个文件）")
        else:
            done += 1
    return done, failed


def keyframe_times(dur_s, highlights) -> "list[float]":
    """要抽的时刻（秒）：**首/中/尾** + 高光窗口中心，去重后 ≤ `KEYFRAME_MAX`。

    ⚠️ 优先级刻意是「首/中/尾 → 高光中心」：帧预算只有 4 张时，**全片覆盖**比多给一个
       高光点更有用（高光中心通常紧挨着中段）。若反过来，高光窗口一多就会把"尾帧"挤掉，
       模型永远看不到结尾画面 —— 那正是 V2 要消灭的盲区。
    """
    d = float(dur_s or 0)
    if d <= 0:
        return []
    wanted = [0.0, d / 2, max(0.0, d - 0.05)]
    wanted += [max(0.0, min(d - 0.05, float(w.get("start", 0) + w.get("end", 0)) / 2))
               for w in (highlights or [])]
    picked: "list[float]" = []
    for t in wanted:
        if any(abs(t - p) < KEYFRAME_MIN_GAP_S for p in picked):
            continue
        picked.append(round(t, 2))
        if len(picked) >= KEYFRAME_MAX:
            break
    return picked


def frame_fingerprint(path) -> dict:
    """素材指纹 = 绝对路径 + 字节数 + mtime(ns)（三者任一变化 ⇒ 缓存作废、重抽）。

    ⛔ 刻意**不做内容哈希**：素材动辄上百 MB，哈希一次就把省下的抽帧成本吃回去 ⇒
       判等只看「同一个路径、同样大小、同样 mtime」。
    ⚠️ 诚实边界：「内容换了、但路径/大小/mtime 被原样保留」（例如带 `-p` 保留时间戳的整文件覆盖）
       本判据**认不出来** —— 见存档 §23.90 的没验证项；要绝对安全就手工 `clear_frames()` 一次
       （它连 `_cache.json` 一起删 ⇒ 缓存立刻作废）。
    """
    p = Path(str(path))
    st = p.stat()
    return {"path": str(p.resolve()), "size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns)}


def frame_usable(p) -> bool:
    """帧还可用吗：**能打开 + 非空 + JPEG 魔数**。

    ⛔ 本机有透明加密驱动（火绒 + TsdEncryptMF）：「文件还在不在」不能只看 `exists()`，
       也不能信 `unlink()` 的返回值 ⇒ 一律以「真能读出来、且非空」为准。
       判不出来（打不开 / 0 字节 / 不是 JPEG）就当**不可用 ⇒ 重抽**（宁可重抽，绝不用陈旧帧）。
    """
    try:
        with open(Path(p), "rb") as fh:
            head = fh.read(3)
            fh.seek(0, os.SEEK_END)
            return head == b"\xff\xd8\xff" and fh.tell() > 0
    except OSError:
        return False


def read_frame_cache(target_dir) -> "dict | None":
    """读指纹 marker（不存在 / 不是 JSON / 不是对象 ⇒ None，一律当缓存未命中）。"""
    try:
        raw = json.loads((Path(target_dir) / FRAME_CACHE_NAME).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def write_frame_cache(target_dir, path, keyframes, times) -> None:
    """写指纹 marker。⛔ 写失败**不算错**：下次判成缓存未命中、多抽一次而已，绝不拖垮素材。"""
    payload = {"fingerprint": frame_fingerprint(path), "keyframes": [str(k) for k in keyframes],
               "times": [float(t) for t in times], "written_at": int(time.time())}
    try:
        atomic_write_text(Path(target_dir) / FRAME_CACHE_NAME,
                          json.dumps(payload, ensure_ascii=False, indent=1), bom=True)
    except Exception:                                          # noqa: BLE001
        pass


def cached_keyframes(path, times, name="", facts_path="") -> "tuple[list[str], list[float]] | None":
    """缓存命中 ⇒ `(帧路径, 时刻)`；否则 `None`（调用方重抽）。

    命中的**全部**条件（缺一即重抽；判据全落在磁盘上，⛔ 不靠任何"返回值说成功"）：
      ① marker 存在且能解析；
      ② 指纹（绝对路径 + 字节数 + mtime）与当前素材**完全相等** —— 素材被换掉、或换目录运行，
         都在这里失效；
      ③ 时刻表与本轮算出来的一致 —— 时长 / 高光窗口变了，旧帧就不是"这套时刻"的帧；
      ④ 记下来的**每一个**帧文件都 `frame_usable`（能打开 + 非空 + JPEG 魔数）。
    """
    target_dir = frames_root(facts_path) / (name or Path(str(path)).name)
    cache = read_frame_cache(target_dir)
    if not cache or cache.get("fingerprint") != frame_fingerprint(path):
        return None
    paths = [str(p) for p in (cache.get("keyframes") or [])]
    kept = [float(t) for t in (cache.get("times") or [])]
    if not paths or len(paths) != len(kept) or [float(t) for t in times] != kept:
        return None
    if not all(frame_usable(p) for p in paths):
        return None
    return paths, kept


def frame_dir_name(path, name, dup_names=()) -> str:
    """关键帧目录名：正常情况就是素材名；**同一轮里撞名**时给目录名加路径短哈希。

    ⛔ 为什么必须处理：帧目录是按**素材名**分的，而 CLI 允许多个目标
       （`aj_probe.py <目录A> <目录B>`）。两个不同目录里的同名素材会撞进同一个
       `aj-frames/<素材名>/`：后一个抽帧时前一个的帧被覆盖 ⇒ **前一个注入的路径指向了
       别的素材的画面**（「陈旧帧冒充当前素材」的同一类错，只是发生在**同一轮内**）。
    ⇒ 只在**真的撞名**时加后缀（`sha1(绝对路径)[:8]`），单目录场景的布局一个字节都不变；
       事实里的 `name` 字段仍是原素材名（这个函数只决定目录）。
    """
    if name not in dup_names:
        return name
    tag = hashlib.sha1(str(Path(str(path)).resolve()).encode("utf-8")).hexdigest()[:8]
    return f"{name}.{tag}"


def probe_keyframes(path, dur_s, highlights, name="", facts_path="") -> "tuple[list[str], list[float], bool]":
    """V2：抽 ≤4 张 JPEG（宽 640）到 `<facts 同级>/aj-frames/<素材名>/<秒>.jpg`，返回
    `(路径, 时刻, 是否复用缓存)`。

    ⛔ 每张都做**产物校验**（文件存在 + 非空 + JPEG 魔数 `FF D8 FF`）：抽帧静默失败
       （0 字节/不是图）时绝不把路径塞进事实 —— 那会让模型 read_image 一个坏文件。

    ⭐ §23.90 缓存（用户口径：**默认照抽**，只是「同一条素材第二次别再抽」）：指纹未变且帧都在
      ⇒ **一次 ffmpeg 都不跑**、直接复用（第三个返回值 = True）；指纹变了 / 帧缺了 / 读不出来
      ⇒ **先清掉本素材目录里的旧帧再重抽**（⛔ 绝不让上一份内容的帧留在同一目录冒充当前素材）。

    `facts_path` = 事实文件路径 ⇒ 帧目录与它**同一个 home**（§23.101：跨 home 死链的修法）。
    """
    times = keyframe_times(dur_s, highlights)
    if not times:
        return [], [], False
    hit = cached_keyframes(path, times, name, facts_path=facts_path)
    if hit:
        return hit[0], hit[1], True
    ffmpeg = jianying_ffmpeg()                  # 只在真要抽时才去注册表找剪映自带的 ffmpeg
    target_dir = frames_root(facts_path) / (name or Path(str(path)).name)
    target_dir.mkdir(parents=True, exist_ok=True)
    stale = _delete_pass(target_dir)            # ⛔ 返回值是**重新扫盘**的结果，不是 unlink 的
    if stale:
        raise OSError(f"重抽前清不掉本素材目录里的 {stale} 个旧文件（{target_dir}）——"
                      f"本机有透明加密驱动，⛔ 绝不把新帧与旧帧混放")
    paths, kept = [], []
    for t in times:
        out = target_dir / f"{t:.2f}.jpg"
        proc = subprocess.run(
            [ffmpeg, "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(path),
             "-frames:v", "1", "-vf", f"scale={KEYFRAME_WIDTH}:-2",
             "-q:v", str(KEYFRAME_QUALITY), str(out)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=_NO_WINDOW)
        if proc.returncode != 0 or not out.is_file() or out.stat().st_size <= 0:
            continue
        with open(out, "rb") as fh:
            if fh.read(3) != b"\xff\xd8\xff":        # JPEG 魔数：不是图就不认
                continue
        paths.append(str(out))
        kept.append(t)
    if paths:
        write_frame_cache(target_dir, path, paths, kept)        # 只有真抽到帧才记指纹
    return paths, kept, False


# ── next35：样片开场帧（0–3s @4fps，长边 640；只给模型看，不改任何判据）──────────────
SAMPLE_OPEN_SECONDS = 3.0
SAMPLE_OPEN_FPS = 4
SAMPLE_FRAME_CAP = 25              # 磁盘上限（含重试/补抽）；实际常规 12 张
SAMPLE_FRAME_LONG_EDGE = 640


def sample_frames_dir(sample_path, facts_path="") -> Path:
    """样片帧目录 = `<同一个 home>/aj-frames/sample-<路径哈希>/`（与素材帧同根）。"""
    digest = hashlib.sha1(str(Path(str(sample_path)).resolve()).encode("utf-8")).hexdigest()[:10]
    return frames_root(facts_path) / f"sample-{digest}"


def probe_sample_opening_frames(sample_path, facts_path="") -> "list[dict]":
    """抽**样片开场帧**：0.00 / 0.25 / … / 2.75s（12 张），长边 640、等比。

    - 已存在且非空的帧直接复用（同一条样片重复分析不重复抽）；
    - 抽不出/不是 JPEG ⇒ 跳过该帧（⛔ 绝不把坏文件塞给模型）；
    - 返回 `[{"t_s": 0.0, "file": "<绝对路径>"}]`；全失败 ⇒ 空表（调用方字段缺省）。
    """
    n = min(int(round(SAMPLE_OPEN_SECONDS * SAMPLE_OPEN_FPS)), SAMPLE_FRAME_CAP)
    times = [round(i / float(SAMPLE_OPEN_FPS), 3) for i in range(max(0, n))]
    if not times:
        return []
    target = sample_frames_dir(sample_path, facts_path)
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        return []
    out = []
    ffmpeg = None
    for i, t in enumerate(times):
        p = target / f"open_{i:04d}.jpg"
        if p.is_file() and p.stat().st_size > 0:
            out.append({"t_s": t, "file": str(p)})
            continue
        if ffmpeg is None:
            try:
                ffmpeg = jianying_ffmpeg()
            except ProbeUnavailable:
                return out
        vf = (f"scale=w='min({SAMPLE_FRAME_LONG_EDGE},iw)':h='min({SAMPLE_FRAME_LONG_EDGE},ih)'"
              f":force_original_aspect_ratio=decrease")
        proc = subprocess.run(
            [ffmpeg, "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(sample_path),
             "-frames:v", "1", "-vf", vf, "-q:v", "5", str(p)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=_NO_WINDOW)
        if proc.returncode != 0 or not p.is_file() or p.stat().st_size <= 0:
            try:
                p.unlink()
            except OSError:
                pass
            continue
        try:
            with open(p, "rb") as fh:
                if fh.read(3) != b"\xff\xd8\xff":
                    p.unlink()
                    continue
        except OSError:
            continue
        out.append({"t_s": t, "file": str(p)})
    return out


# ── L1''：节拍点（PCM → numpy，纯计算） ──────────────────────────────────────

def _climax_window(climax_s: float, onsets, pad: float = 0.5) -> "list[float] | None":
    """高潮的**可用窗口** = [climax − 缓冲, climax + 缓冲]，缓冲尽量对齐到鼓点（§23.58）。

    音乐时长不足 0.4s 之类算不出来 ⇒ 返回 `None`（模型照旧用 `climax_s` 自己判断）。
    """
    try:
        if climax_s is None or climax_s <= pad:
            return None
        before = [o for o in (onsets or []) if 0.05 < o <= climax_s - 0.15]
        after = [o for o in (onsets or []) if o >= climax_s + 0.15]
        start = max(before) if before else climax_s - pad      # 往前找最近的鼓点
        stop = min(after) if after else climax_s + pad         # 往后找最近的鼓点
        # 窗口太窄（鼓点挨得极近）⇒ 保底各留 0.3s，否则"缓冲"等于没有
        if climax_s - start < 0.25:
            start = climax_s - 0.3
        if stop - climax_s < 0.25:
            stop = climax_s + 0.3
        return [round(max(start, 0.0), 2), round(stop, 2)]
    except Exception:                                          # noqa: BLE001
        return None


def annotate_beat_coverage(meta: dict, max_seconds: int = BEAT_MAX_SECONDS) -> None:
    """素材级节拍事实的**截断标注**（L1 欠账，AJ-OPEN-ITEMS #57）。

    ⛔ 不能让它冒充「音轨到这里就结束」：`probe_beats()` 只解前 `BEAT_MAX_SECONDS` 秒，
       长素材（实测 187.5s 的 `大样片.mp4`）后面的 onset **根本不存在**。
       实测教训见 `SAMPLE_ENGINE` 注释：`beats.covered_s` 截断被当成"样片只有 120s"。
    ⇒ 只在「覆盖长度明显短于画面」时补三个键：`covered_s` / `capped` / `covered_note`；
      `json_beat_sync` / `json_sample_deviation` 据此**不判**覆盖范围外的切点（没测≠没对上）。
    ⛔ 读不到时长、或没有音轨 ⇒ 什么都不写（字段缺席即不判，⛔ 不猜原因）。
    """
    beats = (meta or {}).get("beats")
    if not isinstance(beats, dict):
        return
    try:
        dur_s = float(meta.get("duration") or 0) / 1_000_000
        cov = float(beats.get("seconds") or 0)
    except (TypeError, ValueError):
        return
    if not dur_s or not cov or cov >= dur_s - 0.5:
        return
    beats["covered_s"] = round(cov, 3)
    if dur_s > max_seconds:
        beats["capped"] = True
        beats["covered_note"] = (f"节拍/响度只覆盖前 {cov:g}s（画面 {dur_s:.1f}s 超过 "
                                 f"BEAT_MAX_SECONDS={max_seconds} 的上限）⇒ 之后没有 onset")
    else:
        beats["covered_note"] = (f"节拍/响度只覆盖前 {cov:g}s，画面 {dur_s:.1f}s"
                                 f"（未复核原因，⛔ 不猜）")


def probe_beats(path, max_seconds=BEAT_MAX_SECONDS, with_envelope=False) -> dict:
    """节拍/onset 时刻（秒）。剪映 ffmpeg 解 PCM，其余全是 numpy。

    ⛔ 不用 `soundfile`：libsndfile **不支持 MP4/AAC**（素材是 H.264+AAC）⇒ 必须走 ffmpeg。

    ⭐ §23.112：`with_envelope=True` 时**额外**给一个 `loudness_dbfs`（响度包络）——
       它是**同一份 RMS 包络**顺手转的 dBFS，⛔ 零额外解码、⛔ 零新依赖，只服务样片画像。
       ⛔ 默认 False ⇒ 事实文件 / 摘要 / 既有判据的输出**逐字节不变**（⛔ 这个新键不进 aj-facts.json）。
    """
    np = _numpy()
    ffmpeg = jianying_ffmpeg()
    raw = _run([ffmpeg, "-v", "error", "-i", str(path), "-t", str(max_seconds),
                "-f", "f32le", "-ac", "1", "-ar", str(BEAT_RATE), "pipe:1"])
    pcm = np.frombuffer(raw, dtype=np.float32)
    if pcm.size < BEAT_FRAME * 2:
        return {"onsets": [], "note": "音频过短或没有音轨"}

    frames = pcm.size // BEAT_FRAME
    env = _rms_envelope(pcm, BEAT_FRAME)                        # RMS 包络（静音段共用同一份）
    diff = np.diff(env)
    diff[diff < 0] = 0.0                                        # 半波整流
    threshold = float(diff.mean() + diff.std())
    onsets = []
    for i in range(1, len(diff) - 1):
        if diff[i] >= threshold and diff[i] >= diff[i - 1] and diff[i] > diff[i + 1]:
            t = i * BEAT_FRAME / BEAT_RATE
            if not onsets or t - onsets[-1] >= BEAT_DEDUP_SECONDS:
                onsets.append(round(t, 3))
    # §7.4 锚点原则：**高潮时刻**（包络峰值）与「峰值有多突出」。复用已算好的 RMS 包络 ⇒ 零额外解码。
    #   ⚠️ 口径实测（2026-10-16）：**峰值/中位数不可用** —— music.wav 算出 3.8 亿（中位数≈0），
    #      静音轨算出 0.00。改用**百分位**：peak/p90 = 1.01(平) vs 1.51(有起伏)，再用 p90/peak
    #      当「持续音」闸门：打点测试音只有 0.04（大部分是静音），正常音轨 0.66~0.99。
    peak_i = int(np.argmax(env))
    peak = float(env[peak_i])
    p90 = float(np.percentile(env, 90))
    rms = float(np.sqrt((pcm ** 2).mean()))
    out = {
        "onsets": onsets,
        "climax_s": round(peak_i * BEAT_FRAME / BEAT_RATE, 2),
        "climax_ratio": round(peak / p90, 2) if p90 > 1e-9 else None,
        "climax_sustain": round(p90 / peak, 3) if peak > 1e-9 else None,
        # ── §23.58 高潮窗口（给"高光片段"用的**可用时段**，不是峰值那一点）────────────
        # 用户实测：直接拿峰值/高光那一刻去切，**切入切出生硬** ⇒ 前后必须各留缓冲。
        # 音乐这一侧的缓冲**对齐到鼓点**（音乐上更自然）：从 climax 往前后各找最近的 onset。
        "climax_pad_s": 0.5,
        "climax_window": _climax_window(
            round(peak_i * BEAT_FRAME / BEAT_RATE, 2), onsets
        ),
        "frames": int(frames),
        "threshold": round(threshold, 5),
        "rms": round(rms, 4),
        "seconds": round(pcm.size / BEAT_RATE, 3),
    }
    # ── V0 静音段（方案 §2）────────────────────────────────────────────────────
    # 复用**同一份** RMS 包络 ⇒ 零额外解码、零新增依赖。全程静音只给 note（见 silence_field）。
    out.update(silence_field(env, BEAT_FRAME / BEAT_RATE, rms))
    if with_envelope:
        # ⭐ §23.112 响度包络：**同一份** RMS 包络 → dBFS（0 dB = 满刻度），
        #    量化口径**复用** `_quantize_curve()`（2 秒一桶、1 位小数、≤180 点）⇒ 体积护栏一致。
        #    ⛔ 数字下限夹到 −120 dB（纯数字静音的 log 会变成 −inf，那不是一个能读的数）。
        db = 20.0 * np.log10(np.maximum(env, 1e-6))
        out["loudness_dbfs"] = _quantize_curve(np.maximum(db, -120.0), BEAT_FRAME / BEAT_RATE)
    return out


# ── §23.91②：本机**已实体化**的 BGM（剪映缓存里的音频 + 卡点）─────────────────────
# 用户口径（2026-10-22）：那份 BGM 名单表（`out/bgm-scan.tsv`）**已决定弃用** ——
#   它是过期数据，⛔ 不进 `prompts/**`；但保留一条小能力：
#   用户在剪映里**用过**某首 BGM ⇒ 音频与卡点数据落到本机缓存 ⇒ AJ 应能**发现**它、
#   并当成可用素材（有名字/有音频路径/有时长/有卡点）。
# 归属钥匙（父 agent 已独立核实过，这里照实现、不重新考古）：
#   · `downLoadcfg` = JSON：`{"list": [{"date", "hex", "path"}, …]}`
#   · `hex` = `md5(str(歌曲id))`（实测：id 7330703981826656295 → 42e79b06… 与文件里一字不差）
#   · 实体文件名 = **内容 md5**（实测 `md5(文件字节)` 与文件名相等），**不是**歌曲 id
# ⛔ `.beat` 那条 hex（样例 `7bcab9ad…`）与 `md5(歌曲id)` 不等 ⇒ **归属未确认**：
#   这里只按「downLoadcfg 同批（时间戳相差 ≤ BGM_BATCH_MS）」给出**候选**，并显式标
#   `beat_pairing="unconfirmed"`，绝不宣称已确认；⛔ 不发明解释。
# ⛔ 只读 + 不联网 + 不碰剪映私有凭证；名单文件**只当只读输入**，缺了就优雅降级（只报 id/路径）。
BGM_CACHE_PARTS = ("JianyingPro", "User Data", "Cache", "music")
BGM_CONFIG_NAME = "downLoadcfg"
BGM_LIST_PARTS = ("out", "bgm-scan.tsv")     # 仓库相对路径（打包后读不到 ⇒ 降级，见 _bgm_name_index）
BGM_BATCH_MS = 10_000                        # 同批判据（毫秒）：取舍见上面的「归属未确认」
BGM_DURATION_MAX = 8                         # 只给前 N 首测时长（AudioMaterial 每首 ~22ms）


def bgm_cache_dir() -> Path:
    """剪映的音频实体目录：`%LOCALAPPDATA%\\JianyingPro\\User Data\\Cache\\music`。"""
    base = os.environ.get("LOCALAPPDATA", "").strip() or str(Path.home() / "AppData" / "Local")
    return Path(base).joinpath(*BGM_CACHE_PARTS)


def _bgm_name_index() -> "tuple[dict, Path | None]":
    """只读名单（`out/bgm-scan.tsv`）⇒ `({歌曲id: 名字}, 路径或 None)`。

    ⚠️ 只当**只读输入**（用户口径：这张表已弃用，⛔ 不进 `references/`）：它只为
       「把 hex 反查成好认的名字」服务，缺了不影响发现能力本身。
    两个候选位置（**实测** 打包后 `out/` 落在 `resources/app/out`，不在 `win-unpacked/out`）：
      · 开发态：`<仓库>/build/aj-lib` ⇒ `parents[2]` = `<仓库>` ⇒ `<仓库>/out/bgm-scan.tsv`
      · 打包态：`resources/aj-lib` ⇒ `parents[1]` = `resources` ⇒ `resources/app/out/bgm-scan.tsv`
    ⛔ 两处都没有就如实返回 `None`（降级：只报 id/路径/卡点，**不编名字**）。
    """
    here = Path(__file__).resolve()
    for cand in (here.parents[2].joinpath(*BGM_LIST_PARTS),
                 here.parents[1].joinpath("app", *BGM_LIST_PARTS)):
        if not cand.is_file():
            continue
        try:
            text = cand.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        idx = {}
        for line in text.splitlines():
            cols = line.split("\t")
            if len(cols) >= 2 and cols[1].strip().isdigit():
                idx[cols[1].strip()] = cols[0].strip()
        return idx, cand
    return {}, None


def _bgm_id_by_hex(hexes, ids) -> "str | None":
    """`hex` 反查歌曲 id：`hex == md5(str(歌曲id))` ⇒ 在候选 id 里逐个试（候选 = 名单里的 id）。"""
    want = {str(h).lower() for h in (hexes or []) if h}
    if not want:
        return None
    for sid in ids:
        if hashlib.md5(str(sid).encode("utf-8")).hexdigest() in want:
            return str(sid)
    return None


def _bgm_config(cache: Path) -> "tuple[list, str]":
    """读 `downLoadcfg` ⇒ `(entries, 状态)`；entries = `[{"hex","path","date"}, …]`。

    状态是**给报告看的事实**：`ok` / `missing` / `bad-json`（⛔ 坏文件不抛异常，只如实说明）。
    """
    cfg = cache / BGM_CONFIG_NAME
    if not cfg.is_file():
        return [], "missing"
    try:
        data = json.loads(cfg.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, ValueError):
        return [], "bad-json"
    rows = data.get("list") if isinstance(data, dict) else None
    out = []
    for row in rows or []:
        if isinstance(row, dict) and row.get("path"):
            out.append({"hex": str(row.get("hex") or "").lower(),
                        "path": str(row["path"]),
                        "date": str(row.get("date") or "")})
    return out, "ok"


def _bgm_same_batch(date_a, date_b) -> bool:
    """两个 `date`（毫秒字符串）是否算「同一批下载」（差 ≤ `BGM_BATCH_MS`）。"""
    try:
        return abs(int(date_a) - int(date_b)) <= BGM_BATCH_MS
    except (TypeError, ValueError):
        return False


def discover_cached_bgm(cache_dir=None) -> dict:
    """发现本机**已实体化**的 BGM（只读、~30ms 量级、任何失败都不抛异常）。

    返回 `{"count", "songs": [...], "beats": [...], "list", "config", "ms", "note"}`：
      · `songs[i]` = `{id, name, audio, bytes, duration_s, beat_path, beat_taps,
        beat_times_ms, beat_interval_ms, beat_pairing}`
        —— `name` 需要名单文件（缺了就是 `None`）；`audio` 是绝对路径（可直接当素材用）。
      · `beats[j]`  = `{path, bytes, hex, taps, times_ms, interval_ms}`：`.beat` 是 JSON
        `{"time":[毫秒,…], …}`，给的是**卡点时刻**（毫秒）—— ⭐ #36（§23.136 真机 ✓）：
        `times_ms` 是**全部**时刻 ✓、`interval_ms` 是中位间隔 ✓（模型据此直接说"每 0.67s 一拍" ✓）
        —— 真机上它曾为拿这些时刻**自己啃 `.beat` 花 4 轮** ✗。但**归属未确认**，所以与歌曲的关联单独放在
        `songs[i].beat_pairing`（`"unconfirmed"`）里，绝不混成「已确认」。
    ⛔ 只读缓存目录，**从不**写入/下载；`downLoadcfg` 坏掉时退化成「只列音频文件」（id/name 为 None）。
    """
    started = time.time()
    cache = Path(cache_dir) if cache_dir else bgm_cache_dir()
    out = {"count": 0, "songs": [], "beats": [], "list": None, "config": "missing",
           "ms": 0, "note": ""}
    try:
        if not cache.is_dir():
            out["note"] = f"剪映音频缓存目录不存在：{cache}"
            out["ms"] = int((time.time() - started) * 1000)
            return out
        names, list_path = _bgm_name_index()
        out["list"] = str(list_path) if list_path else None
        entries, status = _bgm_config(cache)
        out["config"] = status
        if status != "ok":
            out["note"] = (f"{BGM_CONFIG_NAME} 不可用（{status}）⇒ 只列音频文件"
                           f"（没有歌曲 id / 名字）")

        beats = []
        for f in sorted(cache.glob("*.beat")):
            taps = 0
            times, mid = [], None
            try:
                data = json.loads(f.read_text(encoding="utf-8-sig", errors="replace"))
                t = data.get("time") if isinstance(data, dict) else None
                taps = len(t) if isinstance(t, list) else 0
                # ⭐ #36（2026-10-27 §23.136 真机 ✓）：⛔ 以前**只留个数**（`taps`）把**时刻扔了** ✗✗
                #    ⇒ 模型为了拿拍点，自己花 **4 轮**去啃这个 `.beat` ✗（而它就是一份明文 JSON ✓
                #    `{"time":[640,1300,1970,…]}` **毫秒** ✓ —— 本函数的注释里早就写着格式 ✓）。
                #    ⇒ 现在把**时刻原样留下** ✓（毫秒 ✓ 与文件一致 ✓）＋ 一个**中位间隔** ✓
                #    （模型据此能直接说"每 0.67s 一拍" ✓ 不用自己算 ✓）。
                if isinstance(t, list):
                    times = [int(x) for x in t if isinstance(x, (int, float))]
                    gaps = sorted(times[i + 1] - times[i] for i in range(len(times) - 1))
                    mid = gaps[len(gaps) // 2] if gaps else None
            except (OSError, ValueError):
                pass
            beats.append({"path": str(f), "bytes": f.stat().st_size, "taps": taps,
                          "times_ms": times, "interval_ms": mid,
                          "hex": next((e["hex"] for e in entries if e["path"] == f.name), "")})
        out["beats"] = beats

        audio_entries = [e for e in entries if Path(e["path"]).suffix.lower() in AUDIO_EXT]
        if not entries:                                 # downLoadcfg 不可用 ⇒ 退化成列文件
            audio_entries = [{"hex": "", "path": f.name, "date": ""}
                             for f in sorted(cache.iterdir())
                             if f.is_file() and f.suffix.lower() in AUDIO_EXT]
        for i, ent in enumerate(audio_entries):
            audio = cache / ent["path"]
            if not audio.is_file():
                continue
            sid = _bgm_id_by_hex([ent["hex"]], list(names)) if ent["hex"] else None
            row = {"id": sid, "name": names.get(sid or ""), "audio": str(audio),
                   "bytes": audio.stat().st_size, "duration_s": None,
                   "beat_path": None, "beat_taps": None, "beat_pairing": None}
            if i < BGM_DURATION_MAX:
                try:                                    # 时长走**现有口径**（AudioMaterial）
                    row["duration_s"] = round(probe_meta(audio)["duration"] / 1_000_000, 3)
                except Exception:                       # noqa: BLE001
                    row["duration_s"] = None            # ⛔ 读不出就如实 None，不猜
            # ⛔ `.beat` 归属未确认：只认「downLoadcfg 同批且唯一」这一种候选
            mates = [b for b in beats if _bgm_same_batch(
                ent["date"], next((e["date"] for e in entries
                                   if e["path"] == Path(b["path"]).name), ""))]
            if len(mates) == 1:
                row["beat_path"] = mates[0]["path"]
                row["beat_taps"] = mates[0]["taps"]
                # ⭐ #36：把**时刻**一起带上 ✓（切点直接用它们 ✓ ⛔ 别让模型自己去啃 `.beat` ✗）
                #    ⚠️ 归属仍是 `unconfirmed` ✓（只按"同批且唯一"配对 ✓）⇒ ⛔ 字段名不许暗示已确认 ✗。
                row["beat_times_ms"] = mates[0].get("times_ms") or []
                row["beat_interval_ms"] = mates[0].get("interval_ms")
                row["beat_pairing"] = "unconfirmed"
            out["songs"].append(row)
        out["count"] = len(out["songs"])
        if out["count"] > BGM_DURATION_MAX and not out["note"]:
            out["note"] = f"时长只测了前 {BGM_DURATION_MAX} 首（省时；其余为 None）"
    except Exception as exc:                            # noqa: BLE001
        # ⛔ 这条能力是锦上添花：任何意外都只如实记 note，**绝不**拖垮感知
        out["note"] = f"本机 BGM 发现失败（{type(exc).__name__}: {exc}）"
    out["ms"] = int((time.time() - started) * 1000)
    return out


# ══ 语音感知（ASR）：素材人声 → 文本 ＋ 时间轴（2026-10-30 · §23.152）════════════════════
# 定位：这是**第 5 道探针**，与 meta / 画面 / 节拍 / 关键帧并列；**2026-11-01 起默认开启**（§23.191）——
#   ① 它会把音频**上传**到 AJ_ASR_URL 指向的识别服务（隐私边界）⇒ 只有**显式关闭**（`allow_network_asr` 写 `no/false/0/off`）才不上传；
#   ② 它有网络成本（串行、429 退避、超时）⇒ 由 `aj_rescan --speech` 统一按预算调度，
#      `probe()` 只提供 `with_speech` 开关，**默认 False**。
# ⛔ 纪律（两条都不许省）：
#   ① **识别失败绝不抛异常**：一条视频识别不出来，不该让整轮感知失败 ⇒ 一律产出一个
#      `{"has_speech": False, "note": "asr-error:…"}` 的字段，让人看得见但流程继续。
#   ② **缓存键必须带引擎标识**：只按文件指纹缓存会留下**旧模型的错结果**（换模型/换版本
#      必须整体失效），所以指纹里拼 `ASR_ENGINE`。命中 ⇒ 0 次上传。
#
# 实测（2026-10-30 本机 · 见档案 §23.151）：29.43s 口播 ⇒ 8.50s / RTF 0.289；
#   187.50s ⇒ 36.34s / RTF 0.194。⚠️ 与选型文档 §12.3 的 0.358 是不同机器/时点，⛔ 别混用。
# 语音识别是**可选能力**：本开源版不自带上游服务，由使用者自备一个兼容
# OpenAI `/v1/audio/transcriptions` 的 multipart 接口，并把完整 URL 写进 `AJ_ASR_URL`。
# 未配置 ⇒ 语音整段跳过（不发任何请求），画面剪辑不受影响。
ASR_URL = (os.environ.get("AJ_ASR_URL") or "").strip()
ASR_ENGINE = (os.environ.get("AJ_ASR_ENGINE") or "openai-compatible").strip() \
    + "|" + ASR_URL     # 缓存键的一部分：换地址/换模型必须整体失效
ASR_MAX_UPLOAD_MB = 50                # 服务端 MaxUploadSize
ASR_CHUNK_S = 600.0                   # 单次上传切段：16k 单声道 600s ≈ 19.2 MB（远低于 50 MB）
ASR_TIMEOUT_S = 330.0                 # 服务端 5 min + 余量
ASR_RETRY_AFTER_MAX_S = 30.0          # 429 时最多等这么久（服务端信号量只有 2，排队正常）
ASR_WALL_S = 720.0                    # 整轮扫描墙钟保险丝（900 − 180 余量；防被第二个进程抢锁）
SPEECH_DIR_NAME = "aj-speech"         # `<同一个 home>/aj-speech/<指纹>.srt|.json`
SPEECH_MAX_CUE_S = 6.0                # 字幕单条上限（行业规范 1–6s）
SPEECH_MIN_CUE_S = 0.6                # 过短的尾巴并进前一条
SPEECH_MAX_CHARS = 16                 # 单条字幕最多这么多个汉字
SPEECH_TOTAL_AUDIO_MAX_S = 1800.0     # 单轮扫描送进去的音频总量上限（30 min，需真机校准）


def speech_root(facts_path="") -> Path:
    """SRT/JSON 缓存目录 = `<同一个 home>/aj-speech`（与 aj-frames 同级、同一套 home 推导）。"""
    return frames_root(facts_path).parent / SPEECH_DIR_NAME


def speech_fingerprint(path) -> dict:
    """语音缓存指纹：绝对路径 ＋ 字节数 ＋ mtime_ns（与 V2 帧缓存同口径）。"""
    p = Path(path).resolve()
    try:
        st = p.stat()
        return {"path": str(p), "size": st.st_size, "mtime_ns": st.st_mtime_ns}
    except OSError:
        return {"path": str(p), "size": 0, "mtime_ns": 0}


def speech_cache_key(path) -> str:
    """指纹 ＋ **引擎标识** ⇒ sha1 前 16 位（`aj-speech/<key>.srt|.json` 的文件名）。"""
    fp = speech_fingerprint(path)
    raw = f"{fp['path']}|{fp['size']}|{fp['mtime_ns']}|{ASR_ENGINE}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _srt_ts(sec: float) -> str:
    """秒 ⇒ `HH:MM:SS,mmm`（SRT 的时间格式；⚠️ 毫秒用逗号，不是点）。"""
    ms = int(round(max(float(sec), 0.0) * 1000))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _srt_seconds(ts: str) -> float:
    """`HH:MM:SS,mmm` ⇒ 秒（也容忍 `MM:SS,mmm` 与点号小数）。"""
    t = ts.replace(",", ".").strip()
    parts = t.split(":")
    try:
        nums = [float(x) for x in parts]
    except ValueError:
        return 0.0
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    return nums[0] if nums else 0.0


def parse_srt_text(text: str) -> "list[dict]":
    """把识别服务返回的 **SRT 全文** 解成 `[{start_s, end_s, text}, …]`。

    ⚠️ 服务的 `text` 字段里装的是**整段 SRT**（含序号与时间行），不是纯文本；
    也容忍"没有时间行"的纯文本返回（那种情况按无 cue 处理，由调用方兜底）。
    """
    cues: "list[dict]" = []
    cur: "dict" = {}
    for raw in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip()
        if "-->" in line:
            try:
                left, right = [x.strip() for x in line.split("-->", 1)]
                cur = {"start_s": _srt_seconds(left), "end_s": _srt_seconds(right)}
            except Exception:                                    # noqa: BLE001
                cur = {}
            continue
        if not line or line.isdigit():
            continue
        if cur and cur.get("start_s") is not None:
            cur["text"] = (cur.get("text", "") + line) if cur.get("text") else line
            cues.append(cur)
            cur = {}
    out = []
    for c in cues:
        t = (c.get("text") or "").strip()
        if not t:
            continue
        s = max(float(c.get("start_s") or 0.0), 0.0)
        e = max(float(c.get("end_s") or 0.0), s)
        out.append({"start_s": round(s, 3), "end_s": round(e, 3), "text": t})
    return out


_PUNCT_CUT = "，。！？、；：…—,.!?;:"


def split_long_cues(cues: "list[dict]", max_s: float = SPEECH_MAX_CUE_S,
                    max_chars: int = SPEECH_MAX_CHARS) -> "list[dict]":
    """⭐ **长段兜底**：识别只按自然停顿（≈800ms）切段 ⇒ 停顿稀疏时会给出十几秒的长段
    （实测：29.43s 口播只出 2 段，20.05s ＋ 9.0s）。直接当字幕会糊成一片。

    规则（不新增依赖）：
      ① 先按标点切；② 仍超长 ⇒ 按字数等分；③ 时间**按字数比例**分配（段内语速近似恒定）；
      ④ 相邻条端点相接、不留缝不重叠；⑤ 过短尾巴并进前一条。
    """
    out: "list[dict]" = []
    for cue in cues or []:
        text = (cue.get("text") or "").strip()
        s, e = float(cue.get("start_s") or 0.0), float(cue.get("end_s") or 0.0)
        span = max(e - s, 0.001)
        if not text:
            continue
        pieces: "list[str]" = []
        if span <= max_s and len(text) <= max_chars:
            pieces = [text]
        else:
            buf = ""
            for ch in text:
                buf += ch
                if ch in _PUNCT_CUT:
                    pieces.append(buf)
                    buf = ""
            if buf.strip():
                pieces.append(buf)
            finer: "list[str]" = []
            # ⭐ 两个上限都要守：**字数**（一行读得完）与**时长**（1–6s）。
            #    只按字数均分会漏掉"话说得很慢"的段（实测 13 字却 9.13s ⇒ 一条字幕挂 9 秒 ✗）。
            n_chars = max(1, (len(text) + max_chars - 1) // max_chars)
            n_time = max(1, int(math.ceil(span / max_s)))
            n_all = max(n_chars, n_time)
            for piece in pieces:
                piece = piece.strip()
                if not piece:
                    continue
                n_piece = max(1, round(n_all * len(piece) / max(len(text), 1)))
                size = (len(piece) + n_piece - 1) // n_piece
                finer.extend(piece[i:i + size] for i in range(0, len(piece), size))
            pieces = finer or [text]
        total_chars = sum(len(p) for p in pieces) or 1
        cursor = s
        for i, piece in enumerate(pieces):
            share = span * (len(piece) / total_chars)
            end = e if i == len(pieces) - 1 else min(cursor + share, e)
            if end - cursor >= 0.05:
                out.append({"start_s": round(cursor, 3), "end_s": round(end, 3),
                            "text": piece.strip()})
            cursor = end
    merged: "list[dict]" = []
    for cue in out:
        if (merged and (cue["end_s"] - cue["start_s"]) < SPEECH_MIN_CUE_S
                and len(merged[-1]["text"]) + len(cue["text"]) <= max_chars * 2):
            prev = merged[-1]
            prev["end_s"] = max(prev["end_s"], cue["end_s"])
            prev["text"] = (prev["text"] + cue["text"]).strip()
        else:
            merged.append(dict(cue))
    return merged


def cues_to_srt(cues: "list[dict]") -> str:
    lines = []
    for i, c in enumerate(cues, 1):
        lines.append(str(i))
        lines.append(f"{_srt_ts(c['start_s'])} --> {_srt_ts(c['end_s'])}")
        lines.append(c["text"])
        lines.append("")
    return "\n".join(lines)


def _extract_wav(path, out_wav: Path, start_s=None, dur_s=None) -> Path:
    """用**剪映自带 ffmpeg** 抽 16k 单声道 s16le（⛔ 不装新依赖、不调系统 ffmpeg）。"""
    ff = jianying_ffmpeg()
    cmd = [ff, "-y", "-v", "error"]
    if start_s:
        cmd += ["-ss", f"{float(start_s):.3f}"]
    cmd += ["-i", str(path)]
    if dur_s:
        cmd += ["-t", f"{float(dur_s):.3f}"]
    cmd += ["-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(out_wav)]
    _run(cmd)
    if not out_wav.exists() or out_wav.stat().st_size == 0:
        raise ProbeUnavailable(f"抽音轨失败：{Path(path).name}")
    return out_wav


def _asr_post(wav: Path) -> "dict":
    """一次 multipart POST（stdlib `urllib`，⛔ 不新增 requests）。429 读 `Retry-After` 退避一次。"""
    import urllib.error                                  # noqa: PLC0415
    import urllib.request                                # noqa: PLC0415
    import uuid                                          # noqa: PLC0415

    if not ASR_URL:
        return {"status": "error",
                "error": "asr-not-configured: set AJ_ASR_URL to an OpenAI-compatible "
                         "/v1/audio/transcriptions endpoint (speech is optional)"}

    data = Path(wav).read_bytes()
    boundary = "----aj" + uuid.uuid4().hex
    head = (f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{Path(wav).name}"\r\n'
            f"Content-Type: audio/wav\r\n\r\n").encode("ascii")
    body = head + data + f"\r\n--{boundary}--\r\n".encode("ascii")
    req = urllib.request.Request(
        ASR_URL, data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    attempts = 2                                     # 429 ⇒ 退避后**再试一次**，不无限重试
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=ASR_TIMEOUT_S) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:200]
            if exc.code == 429 and attempt + 1 < attempts:
                wait = 5.0
                try:
                    wait = min(float((exc.headers or {}).get("Retry-After") or 5.0),
                               ASR_RETRY_AFTER_MAX_S)
                except Exception:                        # noqa: BLE001
                    pass
                time.sleep(max(wait, 1.0))
                continue
            kind = "busy" if exc.code == 429 else ("timeout" if exc.code == 504 else "http")
            return {"status": "error", "error": f"{kind} {exc.code}: {detail}"}
        except Exception as exc:                         # noqa: BLE001
            return {"status": "error", "error": f"network: {type(exc).__name__}: {exc}"}
    return {"status": "error", "error": "busy 429: 重试用尽"}


def probe_speech(path, facts_path="", dur_s=None, force=False,
                 wall_until=None) -> "dict":
    """把一条素材的**人声**变成 `speech` 字段（文本 ＋ 时间轴 ＋ 现成 SRT）。

    返回（**任何失败都只体现在 `note` 里，绝不抛异常**）：
      `{has_speech, engine, audio_s, speech_s, speech_ratio, chars, cps, cues, segments,
        srt_path, srt_raw_path, cached, note, uploads, wall_ms}`

    ⛔ 调用方必须先用 `aj_rescan.asr_permission()` 确认**未被显式关闭**（缺键即开，§23.191）；本函数只做事、不判许可。
    """
    import tempfile                                      # noqa: PLC0415

    started = time.time()
    out = {"engine": ASR_ENGINE, "cached": False, "uploads": 0, "note": "",
           "has_speech": False, "audio_s": 0.0, "speech_s": 0.0, "speech_ratio": 0.0,
           "chars": 0, "cps": 0.0, "cues": [], "segments": [],
           "srt_path": "", "srt_raw_path": ""}
    try:
        root = speech_root(facts_path)
        root.mkdir(parents=True, exist_ok=True)
        key = speech_cache_key(path)
        json_cache = root / f"{key}.json"
        srt_cache = root / f"{key}.srt"
        if not force and json_cache.exists() and srt_cache.exists():
            cached = json.loads(json_cache.read_text(encoding="utf-8-sig"))
            if isinstance(cached, dict) and cached.get("engine") == ASR_ENGINE:
                cached.update(cached=True, uploads=0,
                              wall_ms=int((time.time() - started) * 1000))
                return cached
        meta = probe_meta(path)
        audio_s = float(dur_s if dur_s is not None else (meta.get("duration") or 0) / 1_000_000)
        if meta.get("no_audio") or meta.get("kind") == "image":
            # ⭐ 图片同样"没有音轨" ⇒ 记成同一件事（⛔ 不要让它落到 `too-short` 那种含糊值）
            out.update(audio_s=round(audio_s, 3), note="no-audio")
            _write_speech_cache(json_cache, srt_cache, out, "")
            return out
        if audio_s <= 0.2:
            out.update(audio_s=round(audio_s, 3), note="too-short")
            return out
        # ── 切段上传（单次 ≤ ASR_CHUNK_S，⛔ 串行：服务端信号量只有 2 且是共享资源）──────
        raw_cues: "list[dict]" = []
        spot = 0.0
        with tempfile.TemporaryDirectory(prefix="aj-speech-") as tmp:
            while spot < audio_s:
                if wall_until is not None and time.time() > wall_until:
                    out["note"] = "wall-budget"
                    break
                chunk = min(ASR_CHUNK_S, audio_s - spot)
                try:
                    wav = _extract_wav(path, Path(tmp) / f"part{int(spot)}.wav",
                                       start_s=spot, dur_s=chunk)
                except Exception as exc:                     # noqa: BLE001
                    # ⭐ ffmpeg 对"没有音频流"报的是 `Output file does not contain any stream`
                    #    ⇒ 这是**事实**（没音轨），不是错误 ⇒ 记 `no-audio` 并缓存，
                    #    ⛔ 别把整条 ffmpeg 命令行塞进 note（真机上那串路径会跟着摘要到处跑）。
                    if "does not contain any stream" in str(exc) or "matches no streams" in str(exc):
                        out.update(note="no-audio")
                        _write_speech_cache(json_cache, srt_cache, out, "")
                        return out
                    raise
                if wav.stat().st_size > ASR_MAX_UPLOAD_MB * 1024 * 1024:
                    out["note"] = "too-large"
                    break
                resp = _asr_post(wav)
                out["uploads"] += 1
                if resp.get("status") != "success":
                    out["note"] = "asr-error: " + str(resp.get("error"))[:180]
                    break
                for cue in parse_srt_text(resp.get("text") or ""):
                    cue["start_s"] = round(cue["start_s"] + spot, 3)
                    cue["end_s"] = round(cue["end_s"] + spot, 3)
                    raw_cues.append(cue)
                spot += chunk
        if raw_cues:
            raw_cues.sort(key=lambda c: c["start_s"])
            cues = split_long_cues(raw_cues)
            chars = sum(len(c["text"]) for c in cues)
            speech_s = round(sum(c["end_s"] - c["start_s"] for c in cues), 3)
            srt_cache.write_text(cues_to_srt(cues), encoding="utf-8")
            raw_path = root / f"{key}.raw.srt"
            raw_path.write_text(cues_to_srt(raw_cues), encoding="utf-8")
            out.update(has_speech=chars > 0, audio_s=round(audio_s, 3), speech_s=speech_s,
                       speech_ratio=round(speech_s / audio_s, 3) if audio_s else 0.0,
                       chars=chars, cps=round(chars / speech_s, 2) if speech_s else 0.0,
                       cues=cues, segments=raw_cues, srt_path=str(srt_cache),
                       srt_raw_path=str(raw_path),
                       note=out["note"] or ("ok" if chars else "music-only"))
        elif not out["note"]:
            out.update(note="empty")
        out["wall_ms"] = int((time.time() - started) * 1000)
        _write_speech_cache(json_cache, srt_cache, out, "")
        return out
    except Exception as exc:                             # noqa: BLE001
        out["note"] = f"asr-error: {type(exc).__name__}: {exc}"[:220]
        out["wall_ms"] = int((time.time() - started) * 1000)
        return out


def _write_speech_cache(json_cache: Path, srt_cache: Path, out: dict, srt_text: str) -> None:
    """原子写（临时文件 ＋ `os.replace`）⇒ ⛔ 不留半写的缓存。

    ⭐ 「没口播」也是**事实**，也要缓存：否则纯音乐/无音轨素材每次运行都会重新切一遍音频、
    白白排队占信号量（真机第 2 次运行就踩到：缓存命中 2 条、仍上传 1 次）。
    ⇒ srt 一律落盘（空串就写空文件），这样命中判据（两个文件都在）对"没口播"同样成立。
    """
    try:
        if not srt_cache.exists():
            srt_cache.write_text(srt_text or "", encoding="utf-8")
        tmp = json_cache.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, json_cache)
    except Exception:                                    # noqa: BLE001
        pass


def speech_cached(path, facts_path="") -> "dict | None":
    """**只读本地缓存**的语音结论（⛔ 不联网、⛔ 不跑 ffmpeg）；没有缓存/引擎不符 ⇒ `None`。

    ⭐ 2026-10-31 真机（重启后 `speech` 整个消失）：`probe()` 每次启动都会**整份重写**事实，
       而语音结果只在 `--speech` 那一趟并进去；`speech_pending()` 又因缓存命中判「都跑过了」
       ⇒ 事实里再也长不回来 ✗。⇒ 需要一条"把缓存搬回事实"的纯本地通路（见下）。
    """
    try:
        root = speech_root(facts_path)
        key = speech_cache_key(path)
        json_cache = root / f"{key}.json"
        srt_cache = root / f"{key}.srt"
        if not (json_cache.exists() and srt_cache.exists()):
            return None
        cached = json.loads(json_cache.read_text(encoding="utf-8-sig"))
        if not isinstance(cached, dict) or cached.get("engine") != ASR_ENGINE:
            return None
        cached.update(cached=True, uploads=0)
        return cached
    except Exception:                                     # noqa: BLE001
        return None


def carry_speech_cache(materials, facts_path="") -> int:
    """把缓存里已有的语音结论补回素材（返回补了几条）；⛔ 已有 `speech` 的不覆盖。

    ⛔ 只补**缓存里真有**的：缓存没有 ⇒ 什么都不写（等于"还没识别"，交给 `--speech` 决定）。
    """
    filled = 0
    for m in (materials or []):
        if not isinstance(m, dict) or isinstance(m.get("speech"), dict):
            continue
        sp = speech_cached(m.get("path") or "", facts_path)
        if isinstance(sp, dict):
            m["speech"] = sp
            filled += 1
    return filled


def speech_hint(m: dict) -> str:
    """一条素材的 `speech` 摘要（摘要行/`[AJ] speech` 行用；无口播返回空串）。"""
    sp = m.get("speech") or {}
    if not sp.get("has_speech"):
        return ""
    return (f"{sp.get('speech_s', 0):.1f}s/{(sp.get('chars') or 0)}字"
            f"/{len(sp.get('cues') or [])}条")


# ══ §23.112 想法 2 第一轮：**MP4 样片 → 手法画像**（2026-10-23）══════════════════════════
# 用户口径：样片是**一个已经剪好的 MP4 成片**（⛔ 不是剪映草稿 ✗）⇒ 只能在**像素 + 音轨**上量。
# 本轮**只做感知**：把"这支成片是怎么剪的"变成人能读懂的画像；⛔ 不做同款生成 ✗（第 2 轮才做）。
#
# ⛔ 纪律（一条不省）：
#   ① **只许加法**：既有 CLI / 字段 / 输出格式一个字不动（既有消费者 = 执行器与判据）。
#      本节新代码**全部**只在 `--sample` 这条新入口上跑；`probe()` / `facts_for_script()` /
#      `render_summary()` 的行为与字节**不受影响**（新字段**不进** aj-facts.json）。
#   ② **一切新结论都是 advisory**：不进 `ALL_CHECKS`、不判 FAIL、不影响任何 rc。
#   ③ **复用既有管线**（⛔ 不另起一套）：解码走 `jianying_ffmpeg()` + `_run()`（剪映自带 ffmpeg，
#      CREATE_NO_WINDOW）；切点走**同一个** `_cuts()`（常量一个字未改）；高光/亮度曲线走
#      `probe_curve()` + `visual_from_curve()`（= 已验收的 V1 口径）；onset/静音/响度走
#      `probe_beats()`（同一份 RMS 包络）；静止/高运动阈值走 `aj_checks` 的既有常量。
#   ④ **不可得就写不可得**（`not_available`）：特效/滤镜/转场的**具体名字或 id** ✗、花字/字幕的
#      **文字内容** ✗（未做 OCR）、贴纸/气泡**素材名** ✗、关键帧/速度曲线的**参数值** ✗、
#      BGM **曲目名** ✗、用了哪条素材的哪一段 ✗（除非同素材夹指纹对上 —— 那是第 3 轮）。
#
# ⭐ 抽帧 / 采样口径（**必须写明**，实测耗时见档案 §23.112）：
#   ① 密采样 pass（切点/转场/运动/画幅/调性）：`fps=<阶梯档>` · `scale=160:90`（**拉伸、不 pad**
#      —— pad 会自己加黑边，那就分不清"素材自带黑边"和"我们加的"）· `rgb24`
#      ⇒ 每帧字节数**已知** = 160×90×3 = 43,200 B（沿用"⛔ 绝不靠字节数反推尺寸"的既有纪律）。
#      luma 用 `probe_frames()` 的**同一个** Rec.601 权重算出 ⇒ 与既有气质指标同标尺。
#   ② 帧率阶梯 `SAMPLE_FPS_LADDER`：取**最大的**一档使总帧数 ≤ `SAMPLE_MAX_FRAMES`
#      （⛔ 不用 `6000/dur` 这种连续值 —— §23.91 实测过本机 ffmpeg 在某些非整数速率形态下退化）。
#   ③ 字幕/花字 pass：**全画面**（⭐ §23.114 用户实测口径：「非底部的位置，也有很多字幕」
#      ⇒ ⛔ 不再只抽底部安全区 ✗）· `fps=1` · gray · 宽 480 —— 与其他 pass 分开是因为
#      要的是"细节"不是"帧差"。⚠️ 全画面帧（480×1067 量级）**按帧流式读**，⛔ 不整段驻留内存
#      （1800 帧 × 512 KB ≈ 922 MB 会爆；旧底部带只有 480×320 ⇒ 276 MB，全画面必须改成流式）。
#   ④ 粗曲线 pass：`probe_curve()` 的 1 fps 口径（= 已验收的公开 `visual`，⛔ 不另立第二套）。
#   ⑤ 音轨：`probe_beats()` 的 PCM（22050 Hz 单声道、帧 512、**前 120s 上限**）。
#       ⚠️ 样片长于 120s ⇒ 音轨类字段只覆盖前 120s，画像里**如实标注**（`audio.coverage_s`）。
SAMPLE_W, SAMPLE_H = 160, 90
SAMPLE_MAX_FRAMES = 6000            # 密采样总帧数上限（内存护栏：6000 帧 luma ≈ 86 MB）
SAMPLE_FPS_LADDER = (10.0, 8.0, 5.0, 4.0, 3.0, 2.0)
# ── 自适应细看（用户方案 2 · §23.208）──────────────────────────────────────────────
#   ⚠️ 实测（2026-11-04，本机 91.27s 样片）：密采样 10fps = 918 ms ≈ 纯解码 1001 ms
#      ⇒ 抽帧密度**几乎不改变耗时**（ffmpeg 的 fps/select 都要先解完整条流）。
#      自适应省的是**出帧量**（numpy/内存）与"细看预算花在哪"；真正的提速杠杆是
#      「三路解码合一」（sample_video_passes）与「复核批量化」（_refine_hard_cuts）。
#   ⛔ 切点判据校准不因粗看而变：粗看区仍是 0.1s 网格上的**隔帧取**（0.2s 步）——
#      切点帧差与步长无关（换镜在一个帧界完成），运动量变大由 `_cuts()` 的局部相对
#      门槛吸收 ⇒ 帧差不做归一化（⛔ 归一化会把切点尖峰一起打折，反而漏刀）。
ADAPT_HEAD_S = 4.0              # 片头细看时长（用户方案 2 的「前 4 秒细看」）
ADAPT_ONSET_HALF_S = 0.5         # 节奏点前后细看半宽（「音频强烈波动的前后细看」）
ADAPT_FLOOR_STEP_S = 0.2         # 粗看区步长（= 密采样网格的隔帧取 ⇒ 5fps 地板）
ADAPT_MAX_ZONES = 60             # 细看区间数护栏（合并后仍超 ⇒ 只留前 60 个）
ADAPT_COVER_UNIFORM = 0.9        # 细看区覆盖 ≥ 这么多 ⇒ 与整段细看没区别 ⇒ 直接 uniform
ADAPT_MIN_DUR_S = 8.0            # 短片自适应省不了几帧、还白冒 t_s 误差 ⇒ 整段细看
TEXT_MERGE_MAX_BYTES = 200 * 1024 * 1024   # 文字流并入合一的体积上限（超了走流式单趟）
ADAPT_FINE_STEP_S = 0.1          # 细看步长 = 阶梯首档的 1/fps（10fps 网格）
SAMPLE_DENSE_CHUNK = 500            # 分块算 luma/帧差（⛔ 不把整片升成 float32 —— 那会吃几百 MB）
SAMPLE_CONTENT_LUMA = APPEARANCE_NEAR_BLACK   # 复用"近黑"阈值判"这帧有没有内容"
CUT_SPREAD_MAX_SECONDS = 0.2        # 换镜在 ≤ 这么长时间内完成 ⇒ 硬切（> 它 ⇒ 渐变）
GRADUAL_FLOOR = 2.0                 # 渐变段的逐帧帧差下限（叠化**到不了**硬切门槛 25）
GRADUAL_MIN_SECONDS = 0.3
GRADUAL_MAX_SECONDS = 4.0
GRADUAL_QUIET_RATIO = 0.6           # 渐变段两侧必须**明显更安静**（否则那是运动不是过渡）
GRADUAL_QUIET_SECONDS = 0.4
TRANSITION_PERSIST_MIN = 20.0       # 前后画面真的换了多少（0~255 平均绝对差）才算"换镜了"
FLASH_UP_MIN = 40.0                 # 闪白：相对两侧抬升多少 luma
FLASH_UP_LEVEL = 180.0              # 并且峰值真的接近白
FLASH_DOWN_MIN = 35.0               # 闪黑：相对两侧下压多少
FLASH_DOWN_LEVEL = 60.0             # 并且谷值真的接近黑
CLUSTER_GAP_S = 0.3                 # 靠得比它更近的候选点**先聚成一簇再分类**
                                    # （闪白/噪声突发天然出两个尖峰：进白 + 出白）
PERSIST_PROBE_S = 0.35              # 取"簇外"前后画面的间距（判"到底换没换"）
# ── 硬切复核 pass（§23.207）──────────────────────────────────────────────────────
#   10fps 密采样会把 0.1~0.2s 的短转场误判成硬切（每步 0.1s ⇒ 过渡只占 1~2 个采样点，
#   跨帧渐变判据又要 ≥0.3s ⇒ 用户真机缺陷 2026-11-03：「我里面用了多种转场，为什么会被认定为硬切」）。
#   ⇒ 对每个「硬切」抽 ±0.6s 的 30fps 小窗，按**形状**复核（⛔ 不是再拍一套绝对阈值）。
REFINE_FPS = 30.0                   # 复核小窗帧率（⛔ 不是密采样的 10fps 阶梯）
REFINE_WINDOW_S = 0.6               # 每个硬切候选抽 ± 它的小窗
REFINE_MAX_WINDOWS = 120            # 硬切超过它 ⇒ 复核**整轮跳过**（护栏，保留原判）
REFINE_SIDE_FRAMES = 8              # 峰两侧 ≥ 它帧（≈0.27s）才谈"前后画面"（⛔ 不够就保守）
REFINE_PEAK_OF_TOTAL = 0.60         # 单帧帧差 ≥ 换镜总量×它 ⇒ 真硬切（整个换镜一个帧界完成）
REFINE_PEAK_MAX_OF_TOTAL = 0.85     # 短转场的峰**不许**接近换镜总量：峰≈总量 = 硬切+运动，
                                    #   不是"跨帧摊开"（实测 15.00s 峰 69.7/总量 34.4 就是这种）
REFINE_RUN_FRAC = 0.30              # 峰邻域连续帧差 ≥ 峰×它 的算"同一段过渡"
REFINE_RUN_MIN = 2                  # 过渡段 ≥ 2 个帧界
REFINE_RUN_MAX = 7                  # ≤ 7 个帧界（≈0.23s）才算短转场；再长像运镜 ⇒ 保守不动
REFINE_SUM_OF_TOTAL = 0.60          # 过渡段帧差总和 ≥ 换镜总量×它 ⇒ 变化是"跨帧摊开"的
REFINE_BASELINE_FRAC = 0.30         # 过渡段两侧必须 ≤ 峰×它（安静 ⇒ 不像持续运动）
REFINE_SPAN_TOL_S = 0.05            # 复核跨度要**包住**事件自己的 t_s（±它）—— 窗口里的峰
                                    # 可能是邻刀（快切连发），包不住 ⇒ 这次复核不算数
REFINE_PEAK_TOL_S = 0.15            # 「硬切确认」要求峰离事件 t_s ≤ 它（防把邻刀的峰算在自己头上）
REFINE_CENTER_S = 0.25              # 峰只在「事件 t_s 映射到窗口的位置 ± 它」里找 —— 10fps 的 t_s
                                    # 误差 ≤0.1s + 抽帧对齐 ≈0.05s ⇒ 0.25s 包得住；⛔ 不许让同窗里
                                    # 更大的邻刀转场抢走 argmax（实测 0.2s 那刀被 0.65s 的抢过）
REFINE_BATCH_FRAMES = int(REFINE_WINDOW_S * 2.0 * REFINE_FPS)   # 批量化小窗每窗帧数（30fps × 1.2s = 36）
SAMPLE_BAR_RATIO = 0.04             # 黑边探针条宽度 = 画面宽/高的 4%（160x90 ⇒ 6 列 / 3 行）
SAMPLE_BAR_DARK = 24.0              # 边缘条平均 luma ≤ 此值 ⇒ 该帧这条边是黑的
SAMPLE_BAR_MAJORITY = 0.6           # ≥ 这么多比例的"有内容帧"都黑 ⇒ 才算黑边（⛔ 别被少数帧骗）
TONE_CONTRAST_HIGH = 75.0           # 对比度（逐帧 luma 标准差的均值）分档 —— 实测标定见 §23.112
TONE_CONTRAST_LOW = 35.0
TONE_SAT_HIGH = 55.0                # 饱和度（逐像素 (max-min)/max 的均值×100）分档
TONE_SAT_LOW = 18.0
TONE_TINT_RATIO = 1.08              # R/B 偏多少算暖/冷（复用 §7.3「色调不统一」同一口径：R/B 比值）
ALIGN_TOLERANCE_MS = 150            # 切点与最近 onset 相差 ≤ 它 ⇒ 算"踩在拍点上"（写进画像，不藏）
ALIGN_MAX_CUTS = 40                 # 逐刀明细的体积护栏
SPEED_SLOW_RATIO = 0.4              # 逐帧帧差 ≤ 全片中位×此值 ⇒ 疑似慢放/近静止（⚠️ 近似）
SPEED_FAST_RATIO = 2.5              # ≥ 中位×此值 ⇒ 疑似快放/急促（⚠️ 近似；⛔ 不给倍率）
SPEED_MIN_SECONDS = 0.8
TEXT_BAND_RATIO = 0.30              # ⚠️ §23.114 起**只是标定基准**：原「底部安全区 = 画面下 30%」
                                    #    口径已废止（改成全画面）。高度窗口用它换算成画幅比例，
                                    #    ⇒ 判据的**像素尺度与 §23.112 一字不差**（见下面两行）。
TEXT_WIDTH = 480
TEXT_MAX_FRAMES = 1800              # 1 fps ⇒ 上限 30 分钟
TEXT_EDGE_T = 48.0                  # |gx|+|gy| ≥ 此值算"笔画边缘"（0~255）
TEXT_ROW_MIN = 0.02                 # 一行里至少这么多比例是边缘像素才算"笔画行"
TEXT_ROW_FACTOR = 3.0               # 行密度 ≥ 全带均值的此倍 ⇒ 算"文字行"
TEXT_COL_FACTOR = 2.0
TEXT_ROW_FLOOR_FACTOR = 2.0         # 块内平均行密度 ≥ 全幅中位行密度的此倍
TEXT_MIN_FILL = 0.15                # ⭐ 块内"笔画像素"占比下限 —— 实测标定（本机合成夹具）：
                                    #    真字幕 0.32~0.54 ✓ ｜ testsrc2 底部纹理 0.067 ✗ ｜
                                    #    SMPTE 彩条底部那排小方块 0.058 ✗ ⇒ 这条把两处误报直接挡掉
                                    #    ⛔ §23.114 一个字未改（全画面扫描时它同时把"黑边分界那条
                                    #       1~2 行的横线"挡在外面：2/16 = 0.125 < 0.15）
TEXT_MIN_WIDTH_RATIO = 0.20         # 块宽 ≥ 画面宽的此比例（字幕是宽块，⛔ 别把小块噪声算进来）
TEXT_MIN_HEIGHT_RATIO = 0.05        # 块高 ≥ 安全区高的此比例（≈ 画面高的 1.5%：一行字总得有那么高）
TEXT_MAX_HEIGHT_RATIO = 0.45        # 块高 ≤ 安全区高的此比例（两行字幕大概 40%）
TEXT_MIN_HEIGHT_FRAC = round(TEXT_MIN_HEIGHT_RATIO * TEXT_BAND_RATIO, 4)   # = 0.015 画幅高
TEXT_MAX_HEIGHT_FRAC = round(TEXT_MAX_HEIGHT_RATIO * TEXT_BAND_RATIO, 4)   # = 0.135 画幅高
                                    # ⭐ 全画面扫描时高度窗口按**画幅比例**给（0.015 / 0.135）
                                    #    ⇒ 与旧「底部 30% 带」里的 5% / 45% 是**同一批像素尺度**
                                    #    （底部带 = 0.30 画幅高 ⇒ 0.05×0.30 = 0.015、0.45×0.30 = 0.135）
TEXT_MAX_BLOCKS = 3                 # 一帧最多报几块（上/中/下同时有字是常态）
TEXT_BLOCK_GAP_FRAC = TEXT_MIN_HEIGHT_FRAC   # 逐块做行向非极大抑制时抹掉的行带余量（= 一个块高）
TEXT_BAR_PAD_FRAC = round(1.0 / SAMPLE_H, 4)  # 黑边排除的余量 = 黑边探针的 **1 行**（画幅高的 1/90
                                    # ≈ 1.1%）：探针只有 90 行分辨率，边界那行可能被摊薄
TEXT_UI_MARGIN_FRAC = 0.08          # 「外圈」= 四边各 8%（界面边框/状态栏/系统手势条的落点）
TEXT_UI_STATIC_STD = 2.0            # 逐像素**时间标准差** ≤ 此值 ⇒ 这块像素"固定不动"（0~255）
TEXT_UI_RING_FIXED = 0.25           # ⭐ 疑似录屏①：外圈固定率 ≥ 此值（实测标定见 §23.114：
                                    #    真录屏样片 0.294；本机 12 支非录屏片 0.000~0.902 里
                                    #    没有一支同时满足①②③ —— 见档案实测表）
TEXT_UI_RING_RATIO = 1.5            # ⭐ ②：外圈固定率 ≥ 内部固定率的此倍（"外圈钉住、里面有在动"）
TEXT_UI_RING_LIT = 0.005            # ⭐ ③：固定的外圈里**非黑**像素占比 ≥ 此值 ⇒ ⛔ 纯黑边不算界面
                                    #    实测标定（§23.114）：真录屏样片 0.0130；纯黑边情形 0.0000
TEXT_COL_GAP_RATIO = 0.08           # ⭐ 块列范围 = 最宽的"连成一片"列段：列间空隙 ≤ 画幅宽的此比例
                                    #    才算同一段。实测（§23.114，@480 宽采样）：同一行字内部的
                                    #    **密集列段**间距可达 **37~46 列**（带字间距的 CJK 字幕/手写体）
                                    #    ⇒ 取 8%（38 列）；而画面另一头的**孤立**边缘距字最宽段
                                    #    ≥ 96 列 ⇒ 仍被挡在框外（⛔ first..last 会把它并进来）
TEXT_STABLE_IOU = 0.35              # 相邻秒的块签名 IoU ≥ 此值且行带位置重合 ⇒ "还是那块"
TEXT_MIN_RUN_SAMPLES = 2            # 连续这么多个 1 秒采样都在 ⇒ 才算"出现一次"

# ⭐ §23.115 文字块的**类型倾向**（⛔ 只给「倾向」，⛔ **不是判定**：本轮不做 OCR ⇒ 一个字都没读）。
#   用户亲手确认的地面真值（真样片）：右上角那一处固定文字块 = **文字贴纸**（⛔ 不是播放器界面、
#   ⛔ 不是误报），而中带那些**逐秒变化**的块更可能才是字幕 ⇒ 每条文字块要给一个**可解释**的倾向。
#   ⛔ 本条纯**加法**：只读既有字段（`seconds` / `samples` / 分带 / 列区间），⛔ 一个字都不许回写
#      进 `text_runs_multi()` 的判据 ⇒ 既有 `TEXT_STABLE_IOU` / `TEXT_MIN_RUN_SAMPLES` 与所有
#      「有没有块」的阈值**一字未改**（回归 S5 逐条钉住）。
TEXT_LEAN_NAME_STICKER = "贴纸/花字倾向"
TEXT_LEAN_NAME_SUBTITLE = "字幕倾向"
TEXT_LEAN_NAME_UNSURE = "判不准"
TEXT_LEAN_LONG_S = 4.0              # ① 停留时长：≥ 这么久 ⇒ 像"长期钉在画面上的贴纸/花字"
TEXT_LEAN_SHORT_S = 2.0             #    停留 ≤ 这么久 ⇒ 像"逐秒换字的字幕"（一条字幕本来就 1~2s）
                                    #    中间（2~4s）**不投票** —— 贴纸与字幕都可能停这么久，如实不猜
TEXT_LEAN_STABLE_SAMPLES = 4        # ③ 签名稳定性：连续这么多个 1 秒采样都稳（仍走既有
                                    #    `TEXT_STABLE_IOU`）⇒ 像固定物；被打成**孤点**（不够
                                    #    `TEXT_MIN_RUN_SAMPLES` 个采样，判据一字未改）⇒ 像逐秒换字的字幕
TEXT_LEAN_CORNER_ROW = round(1.0 / 6.0, 4)   # ② 「角标位」的行中心上限 = 画幅高的 1/6（贴顶端）
TEXT_LEAN_W_CORNER = 2              # ⚠️ **判断取舍**（写进档案）：角标位（贴顶端 + 列贴到外圈）投
                                    #    **两票** —— 字幕几乎不坐在这个位置（它得让人看清全句）；
                                    #    其余**上带**只投 1 票（§23.114 实测「非底部也有很多字幕」，
                                    #    所以上带本身不算强证据）。⛔ 票数平手或双方无票 ⇒ 判不准
TEXT_LEAN_W_PLAIN = 1
TEXT_LEAN_OVERLAP = 0.5             # 判"**同一处**"的行带/列区间重合下限（与 `text_runs_multi()`
                                    #    判"还是那块"的行带重合 0.5 是同一个口径，⛔ 不另立尺度）
TEXT_LEAN_NOT_A_VERDICT = (
    "⚠️ **只是倾向，不是判定**：本轮**不做 OCR**（一个字都没读）⇒ 说不出写的是什么字、也说不出"
    "贴纸/花字的**素材名**；同一位置被拆成多段时，说不出是同一件还是几件；⛔ 判不准的就如实写"
    "「判不准」并把测量值留在旁边，⛔ 不许硬凑成一个倾向")
# 用户**亲手确认**的地面真值（⭐ 这是**人的确认**，不是探针判出来的；探针在这里只给「倾向」）。
# ⛔ 只用于**标注**（命中就附一句人的确认），⛔ **不参与投票** ⇒ 倾向还是三维度自己算出来的。
TEXT_LEAN_HUMAN_TRUTH = (
    {"row_frac": (0.011, 0.146), "col_frac": (0.64, 0.99), "tolerance": 0.03,
     "what": "文字贴纸",
     "note": ("用户**亲手确认**（地面真值）：这一处（行 0.011~0.146 / 列 0.64~0.99，停留 "
              "2.0~14.0s 与 21.0~29.0s）就是**文字贴纸** —— ⛔ 不是播放器界面、⛔ 也不是误报；"
              "用户同时指出「中带那些**逐秒变化**的块更可能才是字幕」。⚠️ 这是**人的确认**，"
              "⛔ 不是探针判定")},
)
SAMPLE_TONE_MAX_FRAMES = 600        # 调性用的帧数上限（挑"有内容"的帧，见 dense_luma）
SAMPLE_SHOTS_MAX = 2000             # ⭐ §23.116：画像里段落**明细**的体积护栏（超长样片只留前 N 段）
SAMPLE_COMPACT_SHOT_LIMIT = 240     # ⭐ §23.116：**精简版**（进事实的那个键）里段落明细的护栏
SAMPLE_COMPACT_FACTS_KEY = "sample"  # ⭐ §23.116：`aj-facts.json` 里的**新键名**（脚本里 AJ_SAMPLE）
# ⭐ §23.154（L3）：画像**跨会话缓存**的引擎标识 —— 算法一改它就得改（缓存按它失效）。
#    与 `ASR_ENGINE` 同一个纪律：缓存 key 里必须带"是哪一版算法算出来的"，否则改了阈值以后
#    旧缓存会一直冒充新结果（实测踩过的正是这一类：`beats.covered_s` 截断被当成"样片只有 120s"）。
SAMPLE_ENGINE = "portrait-20261104"
SAMPLE_CACHE_DIR_NAME = "aj-sample-cache"

# ⛔ 画像里**必须**明说的不可得项（逐字进 `not_available`，⛔ 不许假装知道）
SAMPLE_NOT_AVAILABLE = [
    "特效 / 滤镜 / 转场的**具体名称或 id**：像素里没有名字（⛔ 不给，也不猜）",
    "花字 / 字幕的**文字内容**：本轮不做 OCR（⛔ 一个字都不读）",
    "贴纸 / 气泡的**素材名**：像素里没有名字",
    "关键帧 / 速度曲线的**参数值**：成片是渲染结果，曲线参数不在像素里",
    "BGM 的**曲目名**：只能从音轨测出节奏与响度，曲目名不可得",
    "用了**哪条素材的哪一段**：除非与素材夹指纹对上（那是第 3 轮的事）",
]
SAMPLE_CLASS_NOTE = ("转场分类是**近似**：只能从像素里分辨「硬切 / 闪白 / 闪黑 / 短转场（0.1~0.2s 级）/ "
                     "渐变叠化（≥0.3s）/ 无明显过渡」这六类；⛔ 说不出剪映里那个转场的具体名字或 id "
                     "（叠化 vs 闪白 vs 故障 vs 胶片漏光的区别**不可得**）；"
                     "「硬切」经 30fps 小窗复核（见 transitions.refine）")


def _brief(text, limit=180) -> str:
    """把异常/ffmpeg 的多行原文压成**一行**（画像里只放能读的短句，⛔ 不把 stderr 原样贴进去）。"""
    s = " ".join(str(text).split())
    return s if len(s) <= limit else s[:max(1, limit - 1)] + "…"


# ⭐ 真机 console 的 stdout 是 **cp936 + errors=strict** ⇒ 一个 GBK 编不出来的字符（⛔ / ⚠️ / ⇒ / ↔）
#    就会让整条命令抛 UnicodeEncodeError 崩掉（实测：本机 `python … | more` 是 UTF-8 看不出来，
#    但**真控制台**是 GBK ⇒ 必须在这里挡住）。人读版一律先"去装饰 + 转 GBK 安全字符"。
SAMPLE_PLAIN_MAP = (
    ("**", ""), ("⛔ ", ""), ("⛔", ""), ("⚠️ ", "注意 "), ("⚠️", "注意"),
    ("\ufe0f", ""), ("⇒", "→"), ("↔", "—"), ("✓", "√"), ("✗", "×"),
)
SAMPLE_GBK_FALLBACK = {"⚠": "注意", "⛔": "", "⇒": "→", "↔": "—", "✓": "√", "✗": "×",
                       "…": "…", "≈": "约", "≥": ">=", "≤": "<=", "×": "x", "±": "+/-",
                       "→": "->", "√": "v", "∈": "in", "·": "."}


def _sample_plain(text) -> str:
    """去掉 markdown 装饰 / 表情记号，再逐字符保证 **GBK 编得出来**（编不出来就换等价物）。"""
    s = str(text)
    for a, b in SAMPLE_PLAIN_MAP:
        s = s.replace(a, b)
    out = []
    for ch in s:
        try:
            ch.encode("gbk")
        except UnicodeEncodeError:
            out.append(SAMPLE_GBK_FALLBACK.get(ch, "?"))
        else:
            out.append(ch)
    return "".join(out)


def sample_analysis_fps(dur_s, max_frames=SAMPLE_MAX_FRAMES, ladder=SAMPLE_FPS_LADDER) -> float:
    """密采样帧率：从**阶梯**里挑最大的一档，使总帧数 ≤ `max_frames`（纯函数，可单测）。

    ⛔ 为什么是阶梯而不是连续值：§23.91 实测过本机 ffmpeg 在 `fps=1/<非整数 step>` 形态下
       **退化成重复第一帧**；整数档位的 `fps=<整数>` 是实测正常的形态 ⇒ 一律走阶梯。
    """
    dur = max(float(dur_s or 0.0), 0.0)
    for fps in ladder:
        if dur <= 0.0 or dur * fps <= max_frames:
            return float(fps)
    return float(ladder[-1])


def adaptive_dense_zones(dur_s, onsets, head_s=ADAPT_HEAD_S, half=ADAPT_ONSET_HALF_S,
                         max_zones=ADAPT_MAX_ZONES, cover_uniform=ADAPT_COVER_UNIFORM,
                         min_dur_s=ADAPT_MIN_DUR_S) -> "list | None":
    """音频引导的**细看区**（纯函数，回归 S15 直钉）：`None` = 整段 uniform（不需要自适应）。

    规则（用户方案 2）：片头 [0, head_s) + 每个 onset ±half，裁剪到 [0, dur)、合并重叠、
    封顶 `max_zones`。三种情况**如实回退 uniform**：短样片（误差不值当）、没 onset
    （没有音频引导）、细看区几乎盖满（≥ cover_uniform ⇒ 与整段细看没区别）。
    ⚠️ onset 只覆盖音轨可解码段（≤ BEAT_MAX_SECONDS）⇒ 超出部分自然落进粗看区。
    """
    dur = float(dur_s or 0.0)
    if dur < min_dur_s or not onsets:
        return None
    ivs = []
    for o in onsets:
        o = float(o)
        if 0.0 <= o <= dur:
            ivs.append([max(0.0, o - half), min(dur, o + half)])
    ivs.append([0.0, min(dur, head_s)])
    ivs = [iv for iv in ivs if iv[1] > iv[0]]
    if not ivs:
        return None
    ivs.sort()
    merged = [ivs[0]]
    for a, b in ivs[1:]:
        if a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    merged = merged[:max_zones]
    cover = sum(b - a for a, b in merged) / dur
    if cover >= cover_uniform:
        return None
    return [(round(a, 3), round(b, 3)) for a, b in merged]


def adaptive_dense_expr(zones, grid_step=ADAPT_FINE_STEP_S) -> str:
    """自适应抽帧的 select 表达式（纯函数）：**整数帧号**区间 + 偶数帧。

    ⛔ 为什么不用 t（秒）比较（实测 known.mp4 翻车）：帧 0 的 pts 是 mpeg4「无效值」（NaN），
       `gte(t,0)*lt(t,b)` 一沾 NaN 整个表达式变 NaN ⇒ select 判 false ⇒ 帧 0 必丢
       （期望 102 只保 101）；`between(n,lo,hi)` 纯整数，NaN 毒不到。
    ⛔ 为什么半开区间要自己算边界：`between` 两端都含；细看区 [a,b) 的 b 恰落在网格点上时
       会多保留一帧。lo/hi 用 ceil(±ε) 把「a 含、b 不含」钉死。
    帧时刻表不由它构造（保留帧 pts 由 framecrc 支路实测，见 `_framecrc_times`）。
    """
    parts = []
    for a, b in zones or []:
        lo = int(math.ceil(float(a) / grid_step - 1e-9))
        hi = int(math.ceil(float(b) / grid_step - 1e-9)) - 1
        if lo <= hi:
            parts.append(f"between(n\\,{lo}\\,{hi})")
    parts.append("eq(mod(n\\,2)\\,0)")
    return "+".join(parts)


def _sample_bad_bytes(what, raw_len, frame_bytes, width, height) -> "str | None":
    """抽帧字节数的**尺寸守卫**（沿用 `check_curve_bytes` 那套纪律）⇒ 不匹配就返回说明。

    ⛔ 尺寸**必须**来自显式给出的宽高；⛔ 绝不靠"字节数能被谁整除"去反推（历史教训见 L523）。
    """
    if raw_len == 0:
        return f"{what} 一帧都没抽到（期望每帧 {frame_bytes} B / {width}x{height}）"
    if raw_len % frame_bytes:
        return (f"{what} 的字节数与固定画幅不匹配（{width}x{height} 每帧应为 {frame_bytes} B，"
                f"实际总计 {raw_len} B）—— 画幅来源被改坏了")
    return None


def frame_luma(rgb_stack):
    """rgb24 帧栈 → luma（**与 `probe_frames()` 逐字同一个 Rec.601 权重**）⇒ 同标尺。

    ⛔ 分块算（调用方负责）：整片升成 float32 会吃几百 MB。
    """
    np = _numpy()
    w = np.array([0.299, 0.587, 0.114], dtype=np.float32)
    return rgb_stack.astype(np.float32) @ w


def frame_means(luma):
    """逐帧平均 luma（分块，⛔ 不整片升 float32）。"""
    np = _numpy()
    n = int(luma.shape[0])
    out = np.empty(n, dtype=np.float32)
    for i in range(0, n, SAMPLE_DENSE_CHUNK):
        stop = min(i + SAMPLE_DENSE_CHUNK, n)
        out[i:stop] = luma[i:stop].astype(np.float32).reshape(stop - i, -1).mean(axis=1)
    return out


def dense_from_bytes(raw, width, height, fps, tone_frames=SAMPLE_TONE_MAX_FRAMES):
    """密采样**字节流 → numpy**（dense_luma 与三合一解码共用同一份，⛔ 口径只有一份）。

    返回 `(luma_u8, rgb_sub, basis, n)`；字节守卫由调用方做（这里的 raw 必须已整除帧字节）。
    """
    np = _numpy()
    frame_bytes = width * height * 3
    n = len(raw) // frame_bytes
    if n < 2:
        raise ProbeUnavailable(f"密采样只抽到 {n} 帧（帧差至少要 2 帧）")
    stack = np.frombuffer(raw, dtype=np.uint8).reshape(n, height, width, 3)
    luma = np.empty((n, height, width), dtype=np.uint8)
    means = np.empty(n, dtype=np.float32)
    for i in range(0, n, SAMPLE_DENSE_CHUNK):
        stop = min(i + SAMPLE_DENSE_CHUNK, n)
        chunk = stack[i:stop].astype(np.float32)
        means[i:stop] = chunk.mean(axis=(1, 2, 3))
        luma[i:stop] = np.clip(chunk @ np.array([0.299, 0.587, 0.114], dtype=np.float32),
                               0, 255).astype(np.uint8)
        del chunk
    content = np.nonzero(means > SAMPLE_CONTENT_LUMA)[0]
    if content.size >= 5:
        stride = max(1, int(math.ceil(content.size / float(tone_frames))))
        pick, basis = content[::stride], "content"
    else:
        keep = max(1, int(round(float(fps))))
        pick, basis = np.arange(0, n, keep), "uniform"
    sub = np.ascontiguousarray(stack[pick])
    del stack
    return luma, sub, basis, n


def dense_luma(path, fps, width=SAMPLE_W, height=SAMPLE_H, tone_frames=SAMPLE_TONE_MAX_FRAMES):
    """密采样 pass：**一次** ffmpeg ⇒ `(luma_u8, rgb_sub, basis, step_s, ms, frames)`。

    只跑 uniform 老口径（⛔ 逐字节不变）。自适应抽帧只走三合一解码
    （`sample_video_passes`，保留帧时刻表靠 framecrc 支路实测）；三合一失败
    ⇒ 调用方**整段回退 uniform 走这里**（优化失败 ⇒ 老老实实老口径，⛔ 不带表硬跑）。

    返回：
      · `luma_u8` = uint8 `(n, H, W)`（省内存；6000 帧 ≈ 86 MB）
      · `rgb_sub` = 调性用的原始 rgb 帧 —— ⭐ **优先挑"有内容"的帧**（最多 `tone_frames` 帧）：
        1 秒均匀取样会在"黑头黑尾"素材上**抽不到内容**（实测 test.mp4：1 秒均匀只有 2 帧有内容
        ⇒ 调性算不出来 ✗）；有内容的帧不足 5 帧才退回 1 秒均匀取样。
      · `basis` = `"content"` / `"uniform"`（画像里**如实写明**调性是哪一种抽样算的）
    """
    np = _numpy()
    ffmpeg = jianying_ffmpeg()
    frame_bytes = width * height * 3
    vf = f"fps={float(fps):.3f},scale={width}:{height}"
    started = time.time()
    raw = _run([ffmpeg, "-v", "error", "-i", str(path),
                "-vf", vf,
                "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
    ms = int((time.time() - started) * 1000)
    bad = _sample_bad_bytes("密采样抽帧", len(raw), frame_bytes, width, height)
    if bad:
        raise ProbeUnavailable(bad)
    luma, sub, basis, n = dense_from_bytes(raw, width, height, fps, tone_frames)
    del raw
    return luma, sub, basis, 1.0 / float(fps), ms, n


def frame_diffs(luma):
    """逐帧帧差（0~255 平均绝对差）—— **不除以帧间隔**。

    ⚠️ 口径（与公开 `visual.motion_curve` 的**有意差别**，写在画像里）：公开曲线是 1 fps
       「每秒运动量」（帧差 ÷ step）；这里要的是"相邻两帧之间变了多少"，
       因为切点判据 `_cuts()` 的绝对门槛 `CUT_MIN_ABS=25` 是**帧差本身**的量纲。
       ⇒ 把"帧间隔"从 1s 缩到 1/fps 后，同一门槛**更严**（快运动要顶到 25 更难）
       ⇒ 不会因为采密了而凭空多出切点（实测见 §23.112）。
    """
    np = _numpy()
    n = int(luma.shape[0])
    out = np.empty(max(n - 1, 0), dtype=np.float32)
    for start in range(0, n - 1, SAMPLE_DENSE_CHUNK):
        stop = min(start + SAMPLE_DENSE_CHUNK, n - 1)
        chunk = luma[start:stop + 1].astype(np.float32)
        out[start:stop] = np.abs(np.diff(chunk, axis=0)).mean(axis=(1, 2))
    return out


def gradual_runs(diff, step, floor=GRADUAL_FLOOR) -> "list[list[int]]":
    """渐变候选段（**叠化的唯一可达路径**）：返回 `[[i0, i1], ...]`（帧差下标，含两端）。

    为什么必须有它：叠化把"换镜"摊到好几帧上 ⇒ **每一帧的帧差都到不了硬切门槛 25**
    ⇒ 只靠 `_cuts()` 永远看不见叠化（这**不是** `_cuts()` 的缺陷：它的口径本来就是"单帧尖峰"）。

    判据（三条同时成立）：
      ① 连续帧差都落在 `[floor, CUT_MIN_ABS)` —— 有变化、但没有哪一帧是"一刀"；
      ② 游程长度在「≥0.3s、≤4.0s」之间（再长就不是过渡而是运镜）；
      ③ **两侧明显更安静**（游程外的 ±0.4s 平均帧差 ≤ 段内均值的 0.6 倍）
         ⇒ 这一条才是"过渡 vs 运动"的分水岭（实测：均匀运动素材两侧同样吵 ⇒ 全被拒掉）。
    """
    np = _numpy()
    n = int(diff.size)
    if n == 0:
        return []
    lo_frames = max(2, int(round(GRADUAL_MIN_SECONDS / max(step, 1e-6))))
    hi_frames = max(lo_frames, int(round(GRADUAL_MAX_SECONDS / max(step, 1e-6))))
    quiet = max(1, int(round(GRADUAL_QUIET_SECONDS / max(step, 1e-6))))
    runs = []
    i = 0
    while i < n:
        if not (floor <= diff[i] < CUT_MIN_ABS):
            i += 1
            continue
        j = i
        while j + 1 < n and floor <= diff[j + 1] < CUT_MIN_ABS:
            j += 1
        if lo_frames <= (j - i + 1) <= hi_frames:
            inside = float(diff[i:j + 1].mean())
            sides = []
            if i > 0:
                sides.append(float(diff[max(0, i - quiet):i].mean()))
            if j + 1 < n:
                sides.append(float(diff[j + 1:min(n, j + 1 + quiet)].mean()))
            if inside > 0 and sides and max(sides) <= GRADUAL_QUIET_RATIO * inside:
                runs.append([i, j])
        i = j + 1
    return runs


def transition_events(luma, diff, step, times=None) -> "list[dict]":
    """把「变化点」变成**人能读懂的**转场事件（纯函数，可单测）。

    五分类（⚠️ **近似**，见 `SAMPLE_CLASS_NOTE`）：
      硬切 / 闪白 / 闪黑 / 渐变叠化 / 无明显过渡
    （「硬切」只是**初判**：`sample_portrait` 会再走 30fps 复核 pass（§23.207），
      0.1~0.2s 的短转场在那里被纠正成第六类「短转场」）
    ⭐ §23.208：`times` = 变步长帧时刻表（自适应粗看时传）⇒ 时刻/跨度/簇距都按**真秒**算；
       `times=None` ⇒ 逐字节走 uniform 老口径（⛔ 老路径一个字不改）。帧数类阈值
       （spread_max/pad）沿用参考步长 `step`（自适应时传细看步长 0.1s）—— 粗看区里
       它们按帧数近似，渐变灵敏度随粗看下降由 30fps 复核与「宁漏勿错」兜底。

    流程（顺序有意义）：
      ① 候选点 = 复用 `_cuts()` 的尖峰 + `gradual_runs()` 的渐变段；
      ② **先聚簇**（间隔 < `CLUSTER_GAP_S`）：闪白/闪黑天然出两个尖峰（进白、出白），
         它们是**一次**转场；⛔ 不聚簇就会把一次闪白报成两次事件；
      ③ 逐簇取"簇外"的前后画面（`PERSIST_PROBE_S`）算 `persist`（到底换没换镜）、
         以及簇内 luma 相对两侧的上下越界（`excursion_up/down`）；
      ④ 分类：先闪白/闪黑（瞬时亮度越界），再渐变（跨数帧且**没有**单帧尖峰），
         再硬切（真的换镜了），剩下的如实叫「无明显过渡」。
    """
    np = _numpy()
    n = int(luma.shape[0])
    if n < 3 or diff.size < 2:
        return []
    luma_mean = frame_means(luma)
    spread_max = max(1, int(round(CUT_SPREAD_MAX_SECONDS / max(step, 1e-6))))
    pad = max(1, int(round(PERSIST_PROBE_S / max(step, 1e-6))))

    spikes = []
    for t in _cuts(diff, step, times=times):             # ⭐ 复用既有切点判据（常量未改）
        if times is None:
            k = int(round(float(t) / step)) - 1          # 时刻 → 帧差下标（_cuts 给的是 (k+1)*step）
        else:
            k = int(np.argmin(np.abs(np.asarray(times) - float(t)))) - 1   # t = times[k'+1] ⇒ 回退到 k'
        if 0 <= k < diff.size:
            spikes.append(k)
    cand = [{"k0": k, "k1": k, "kind": "sharp"} for k in sorted(set(spikes))]
    cand += [{"k0": i0, "k1": i1, "kind": "gradual"} for i0, i1 in gradual_runs(diff, step)]
    if not cand:
        return []
    cand.sort(key=lambda c: (c["k0"], c["k1"]))
    clusters = []
    for c in cand:
        if clusters:
            if times is None:
                gap = (c["k0"] - clusters[-1][-1]["k1"]) * step
            else:
                gap = times[c["k0"]] - times[clusters[-1][-1]["k1"]]
            if gap <= CLUSTER_GAP_S:
                clusters[-1].append(c)
                continue
        clusters.append([c])

    def _t_of(k):
        return round(times[k], 2) if times is not None else round(k * step, 2)

    events = []
    for cl in clusters:
        k0 = min(c["k0"] for c in cl)
        k1 = max(c["k1"] for c in cl)
        peak = float(diff[k0:k1 + 1].max())
        b0, b1 = max(0, k0 - pad), k0 + 1          # 簇外"之前"（含最后一帧"旧画面"）
        a0, a1 = k1 + 1, min(n, k1 + 2 + pad)      # 簇外"之后"（含第一帧"新画面"）
        bimg = luma[b0:b1].astype(np.float32).mean(axis=0)
        aimg = luma[a0:a1].astype(np.float32).mean(axis=0) if a1 > a0 else bimg
        persist = float(np.abs(aimg - bimg).mean())
        before_level = float(luma_mean[b0:b1].mean())
        after_level = float(luma_mean[a0:a1].mean()) if a1 > a0 else before_level
        span_mean = luma_mean[k0:min(n, k1 + 2)]
        in_peak = float(span_mean.max()) if span_mean.size else before_level
        in_trough = float(span_mean.min()) if span_mean.size else before_level
        exc_up = round(in_peak - max(before_level, after_level), 2)
        exc_dn = round(min(before_level, after_level) - in_trough, 2)
        span_frames = int(k1 - k0 + 1)
        ev_common = {
            "persist": round(persist, 2),
            "peak_diff": round(peak, 2),
            "span_frames": span_frames,
            "excursion_up": exc_up,
            "excursion_down": exc_dn,
            "before_luma": round(before_level, 1),
            "after_luma": round(after_level, 1),
        }
        if exc_up >= FLASH_UP_MIN and in_peak >= FLASH_UP_LEVEL:
            events.append(dict(ev_common, t_s=_t_of(k0 + 1),
                               span_s=[_t_of(k0), _t_of(k1 + 1)],
                               cls="闪白", why=f"簇内峰值 luma {in_peak:.0f} 高出两侧 {exc_up:.0f}"))
            continue
        if exc_dn >= FLASH_DOWN_MIN and in_trough <= FLASH_DOWN_LEVEL:
            events.append(dict(ev_common, t_s=_t_of(k0 + 1),
                               span_s=[_t_of(k0), _t_of(k1 + 1)],
                               cls="闪黑", why=f"簇内谷值 luma {in_trough:.0f} 低于两侧 {exc_dn:.0f}"))
            continue
        if span_frames > spread_max and peak < CUT_MIN_ABS and persist >= TRANSITION_PERSIST_MIN:
            events.append(dict(ev_common, t_s=round((_t_of(k0) + _t_of(k1 + 1)) / 2.0, 2),
                               span_s=[_t_of(k0), _t_of(k1 + 1)],
                               cls="渐变叠化",
                               why=f"{span_frames} 帧内渐变完成、单帧帧差最大只有 {peak:.1f}"
                                   f"（不到硬切门槛 {CUT_MIN_ABS:.0f}）、两侧安静"))
            continue
        if persist >= TRANSITION_PERSIST_MIN:
            # ⛔ 硬切**逐刀**报（聚簇只是为了让闪白/噪声突发算一次）：快剪片每秒好几刀，
            #    把它们合并成一次事件会把"每秒切几次"直接算错。
            for c in cl:
                kk = c["k0"] if c["kind"] == "sharp" else c["k1"]
                events.append(dict(ev_common, t_s=_t_of(kk + 1),
                                   span_s=[_t_of(kk), _t_of(kk + 1)],
                                   cls="硬切",
                                   why=f"单帧帧差 {float(diff[kk]):.1f} ≥ {CUT_MIN_ABS:.0f}，"
                                       f"前后画面真的换了 {persist:.1f}（0~255 平均绝对差）"))
            continue
        events.append(dict(ev_common, t_s=_t_of(k0 + 1),
                           span_s=[_t_of(k0), _t_of(k1 + 1)],
                           cls="无明显过渡",
                           why=f"帧差尖峰 {peak:.1f} 但前后画面只差 {persist:.1f}"
                               f"（没真的换镜）、也没有亮度越界 ⇒ 更像运动/噪点，不是过渡"))
    events.sort(key=lambda e: e["t_s"])
    return events


def _refine_window_verdict(win, center_rel_s=None, center_tol=None) -> dict:
    """30fps 小窗的形状判词（纯函数，回归 S13 直接钉它）。

    三态：
      · "hard_cut"：整次换镜在**一个帧界**完成（单帧帧差 ≥ 换镜总量的 `REFINE_PEAK_OF_TOTAL`）；
      · "short_transition"：换镜摊在 2~7 个帧界上、两侧安静 —— 10fps 密采样把这类误判成硬切；
      · "inconclusive"：哪条都够不上（持续运动/转场重叠/窗口太短）⇒ 保守保留原判。

    `center_rel_s`：本刀在窗口里的**相对时刻**（事件 t_s − 抽帧起点）。给定时峰只在
    `±center_tol` 邻域里找 —— ⛔ 不许让同窗里更大的邻刀转场抢走 argmax。
    ⭐ §23.208：`center_tol` 随密采样最大步长自适应（粗看区 t_s 误差更大），默认保持
        §23.207 的 `REFINE_CENTER_S`（uniform 10fps 时逐字节不变）。

    ⛔ 为什么用"换镜总量"做锚而不是再拍一套绝对阈值：30fps 下短转场的每帧界只分到总量的
       一小份（实测 3.00s 那刀峰值只有 15，绝对门槛 25 会直接漏掉它）；而真硬切的峰 ≈ 总量本身。
    """
    np = _numpy()
    n = int(win.shape[0])
    if n < 4:
        return {"verdict": "inconclusive", "why": f"小窗只有 {n} 帧"}
    wf = win.astype(np.float32)
    diffs = np.abs(np.diff(wf, axis=0)).mean(axis=(1, 2))
    p = int(np.argmax(diffs))
    if center_rel_s is not None:
        tol = REFINE_CENTER_S if center_tol is None else center_tol
        lo = max(0, int(math.floor((center_rel_s - tol) * REFINE_FPS)))
        hi = min(int(diffs.size) - 1, int(math.ceil((center_rel_s + tol) * REFINE_FPS)))
        if lo <= hi:
            p = lo + int(np.argmax(diffs[lo:hi + 1]))
    peak = float(diffs[p])
    if peak <= 0.0:
        return {"verdict": "inconclusive", "why": "小窗里没有任何帧差"}
    side = REFINE_SIDE_FRAMES
    pre0 = p + 1 - side                    # 帧 p 是"旧画面"最后一帧（帧界在 p → p+1）
    post1 = p + 1 + side
    if pre0 < 0 or post1 > n:
        return {"verdict": "inconclusive",
                "why": f"峰离窗口边太近（两侧取不满 {side} 帧）⇒ 保守保留原判"}
    pre_img = wf[pre0:p + 1].mean(axis=0)
    post_img = wf[p + 1:post1].mean(axis=0)
    total = float(np.abs(post_img - pre_img).mean())
    if total < 8.0:
        return {"verdict": "inconclusive",
                "why": f"两侧画面只差 {total:.1f}（10fps 原判的换镜没兑现）⇒ 保留原判"}
    i = j = p
    while i > 0 and diffs[i - 1] >= REFINE_RUN_FRAC * peak:
        i -= 1
    while j + 1 < int(diffs.size) and diffs[j + 1] >= REFINE_RUN_FRAC * peak:
        j += 1
    run_len = j - i + 1
    run_sum = float(diffs[i:j + 1].sum())
    outside = np.concatenate((diffs[:i], diffs[j + 1:])) if i > 0 or j + 1 < diffs.size else None
    baseline = float(outside.mean()) if outside is not None and outside.size else 0.0
    dt = 1.0 / float(REFINE_FPS)
    peak_s = round((p + 0.5) * dt, 3)
    out = {"verdict": "inconclusive", "peak": round(peak, 1), "total": round(total, 1),
           "peak_s": peak_s, "run_frames": run_len, "run_start_s": round(i * dt, 3),
           "run_end_s": round((j + 2) * dt, 3),
           "run_sum": round(run_sum, 1), "baseline": round(baseline, 1)}
    if run_len == 1 and peak >= REFINE_PEAK_OF_TOTAL * total:
        out.update(verdict="hard_cut",
                   why=f"整个换镜一个帧界完成（峰 {peak:.1f} ≥ 换镜总量 {total:.1f}"
                       f"×{REFINE_PEAK_OF_TOTAL}）")
    elif REFINE_RUN_MIN <= run_len <= REFINE_RUN_MAX and run_sum >= REFINE_SUM_OF_TOTAL * total \
            and baseline <= REFINE_BASELINE_FRAC * peak and peak < REFINE_PEAK_MAX_OF_TOTAL * total:
        out.update(verdict="short_transition",
                   why=(f"换镜摊在 {run_len} 个帧界（≈{round(run_len * dt * 1000)}ms）上完成、"
                        f"帧差总和 {run_sum:.1f} ≈ 换镜总量 {total:.1f}、峰只有总量的 "
                        f"{round(peak / max(total, 1e-6) * 100):.0f}%、两侧安静（基线 {baseline:.1f}）"
                        f"⇒ 短转场（10fps 密采样只占 1~2 个采样点才被误判成硬切）"))
    else:
        out["why"] = (f"峰 {peak:.1f}（总量的 {round(peak / max(total, 1e-6) * 100):.0f}%）、"
                      f"连续帧界 {run_len} 个 / 总和 {run_sum:.1f} / 基线 {baseline:.1f}"
                      f"⇒ 不像一刀也不像短转场（运动/转场重叠/窗口被邻刀占了），保留原判")
    return out


def _refine_hard_cuts(events, path, dur_s, step_tol=None) -> "tuple[list, dict]":
    """⭐ §23.207：硬切复核 pass —— 对每个「硬切」抽 ±`REFINE_WINDOW_S` 的 30fps 小窗按形状复核。

    ⭐ §23.208（自适应 + 批量化）：
      · `step_tol` = 密采样**最大步长**（自适应抽帧时 0.2s / uniform 10fps 时 0.1s）⇒ 峰定位与
        中心对齐的容差随它放宽：`max(旧容差, step_tol + 0.05)` —— uniform 时与旧口径一模一样。
      · 不贴边的小窗（窗长恰好 2×REFINE_WINDOW_S）合成**一个 ffmpeg 进程**（多输入 →
        fps=30 + trim=duration=1.2 → concat ⇒ 每窗恰好 REFINE_BATCH_FRAMES 帧；实测 91s
        样片 42 窗合批 ≈ 逐窗总和的 97% —— ⛔ 没省解码（seek+解码占大头），省的是**进程数**：
        43 个进程 → 2 个）；贴边小窗仍逐窗跑。⛔ 批失败（进程报错/字节数对不上）⇒
        全部退化成逐窗（保正确，不保快）。

    ⛔ 纪律（与 `sample_portrait` 的单条能力隔离同款）：
      · 只重分类，**绝不增删事件**（S1 的 `count == 6` 与 `classes ==` 回归锁着）；
      · 任何一步失败（找不到 ffmpeg / 抽帧字节不符 / 窗口太短 / 护栏超限）⇒ 保留原判 + 记 note；
      · 结果写进事件的 `refined` 字段（对原 `cls`/`t_s` 纯加法，⛔ 不动其它字段）。
    返回 `(events, refine)`；`refine` 写进画像 `transitions.refine`（⛔ 不写盘、不碰素材目录）。
    """
    np = _numpy()
    tol = float(step_tol or 0.0) + 0.05
    peak_tol = max(REFINE_PEAK_TOL_S, tol)
    center_tol = max(REFINE_CENTER_S, tol)
    out = {"fps": REFINE_FPS, "window_s": REFINE_WINDOW_S, "windows": 0,
           "reclassified": 0, "confirmed": 0, "inconclusive": 0,
           "batched": 0, "batch_ms": 0, "note": ""}
    src = list(events or [])
    hard = [e for e in src if e.get("cls") == "硬切"]
    if not hard:
        return src, out
    if len(hard) > REFINE_MAX_WINDOWS:
        out["note"] = f"硬切 {len(hard)} 刀超过护栏 {REFINE_MAX_WINDOWS} ⇒ 复核整轮跳过（保留原判）"
        return src, out
    try:
        ffmpeg = jianying_ffmpeg()
    except ProbeUnavailable as exc:
        out["note"] = f"复核跳过（{_brief(exc)}）"
        return src, out
    frame_bytes = SAMPLE_W * SAMPLE_H
    full_s = REFINE_WINDOW_S * 2.0

    def judge(e, t, start, length, win):
        """对**一个已抽好的小窗**做三态判决 + 记账（⛔ 不碰事件集合，只产新事件 dict）。"""
        out["windows"] += 1
        center = t - start
        v = _refine_window_verdict(win,
                                   center_rel_s=center if 0.0 <= center <= length else None,
                                   center_tol=center_tol)
        if v["verdict"] == "hard_cut":
            if abs(start + v["peak_s"] - t) > peak_tol:
                # ⛔ 窗口里的峰可能是邻刀的（快切连发）⇒ 这次确认不算数
                out["inconclusive"] += 1
                return dict(e, refined="30fps 复核存疑 ⇒ 保留原判",
                            why=f"{e.get('why', '')}；30fps 复核：峰在 "
                                f"{round(start + v['peak_s'], 2)}s，离本刀 {t}s 超过 "
                                f"{round(peak_tol, 2)}s（邻刀/连发占了窗口）")
            out["confirmed"] += 1
            return dict(e, refined="30fps 复核：硬切",
                        why=f"{e.get('why', '')}；30fps 复核：{v['why']}")
        if v["verdict"] == "short_transition":
            span = [round(start + v["run_start_s"], 2), round(start + v["run_end_s"], 2)]
            if not (span[0] - REFINE_SPAN_TOL_S <= t <= span[1] + REFINE_SPAN_TOL_S):
                # ⛔ 复核出的跨度没包住本刀时刻 ⇒ 峰是窗口里别的刀，重分类不算数
                out["inconclusive"] += 1
                return dict(e, refined="30fps 复核存疑 ⇒ 保留原判",
                            why=f"{e.get('why', '')}；30fps 复核：窗口里的峰在 "
                                f"{span[0]}~{span[1]}s，包不住本刀 {t}s（邻刀/连发占了窗口）")
            out["reclassified"] += 1
            return dict(e, cls="短转场", span_s=span, span_frames=int(v["run_frames"]),
                        refined="30fps 复核：短转场",
                        why=f"{v['why']}（原判「硬切」@ {t}s）")
        out["inconclusive"] += 1
        return dict(e, refined="30fps 复核存疑 ⇒ 保留原判",
                    why=f"{e.get('why', '')}；30fps 复核：{v['why']}")

    # 先给每刀排计划：原样 / 窗太短 / 贴边逐窗 / 不贴边（可合批）
    jobs = []
    for e in src:
        if e.get("cls") != "硬切":
            jobs.append(("as_is", e, None))
            continue
        t = float(e.get("t_s") or 0.0)
        start = max(0.0, t - REFINE_WINDOW_S)
        length = min(full_s, float(dur_s or 0.0) - start)
        if length < REFINE_WINDOW_S * 0.8:
            jobs.append(("short", e, (t, start, length)))
        elif length >= full_s - 1e-6:
            jobs.append(("batch", e, (t, start, full_s)))
        else:
            jobs.append(("edge", e, (t, start, length)))
    batch_jobs = [i for i, j in enumerate(jobs) if j[0] == "batch"]

    # ⭐ §23.208：不贴边的小窗合一个进程（实测 91s 样片 42 窗 ≈ 逐窗总和的 97%，
    #   省的不是解码是进程数 43→2；⛔ 起点必须用 (t, start, full_s) 的 start，用 t 会整窗右移 0.6s）
    batch_done = {}
    if len(batch_jobs) >= 2:
        started = time.time()
        try:
            raw = _run_refine_batch(ffmpeg, path, [jobs[i][2][1] for i in batch_jobs])
        except ProbeUnavailable as exc:
            raw = b""
            out["note"] = f"复核批量进程失败（{_brief(exc)}）⇒ 全部退化为逐窗"
        if raw and len(raw) != len(batch_jobs) * REFINE_BATCH_FRAMES * frame_bytes:
            out["note"] = (f"复核批量抽帧字节不符（{len(raw)}/"
                           f"{len(batch_jobs) * REFINE_BATCH_FRAMES * frame_bytes}）⇒ 全部退化为逐窗")
            raw = b""
        if raw:
            out["batched"] = len(batch_jobs)
            out["batch_ms"] = int((time.time() - started) * 1000)
            wins = np.frombuffer(raw, dtype=np.uint8).reshape(
                len(batch_jobs), REFINE_BATCH_FRAMES, SAMPLE_H, SAMPLE_W)
            for k, i in enumerate(batch_jobs):
                _kind, e, (t, start, length) = jobs[i]
                batch_done[i] = judge(e, t, start, length, wins[k])

    redone = []
    for i, (kind, e, arg) in enumerate(jobs):
        if kind == "as_is":
            redone.append(e)
        elif kind == "short":
            out["inconclusive"] += 1
            redone.append(dict(e, refined="复核窗口不够（片头/片尾）⇒ 保留原判"))
        elif i in batch_done:
            redone.append(batch_done[i])
        else:  # 贴边窗 / 批退化：逐窗抽帧
            t, start, length = arg
            try:
                raw = _run([ffmpeg, "-v", "error", "-ss", f"{start:.3f}", "-t", f"{length:.3f}",
                            "-i", str(path),
                            "-vf", f"fps={REFINE_FPS:.3f},scale={SAMPLE_W}:{SAMPLE_H}",
                            "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"])
            except ProbeUnavailable as exc:
                out["note"] = f"复核中途失败（{_brief(exc)}）⇒ 保留原判"
                return src, out
            bad = _sample_bad_bytes("硬切复核抽帧", len(raw), frame_bytes, SAMPLE_W, SAMPLE_H)
            if bad:
                out["inconclusive"] += 1
                redone.append(dict(e, refined="复核抽帧字节不符 ⇒ 保留原判"))
                continue
            win = np.frombuffer(raw, dtype=np.uint8).reshape(
                len(raw) // frame_bytes, SAMPLE_H, SAMPLE_W)
            redone.append(judge(e, t, start, length, win))
    return redone, out


def _run_refine_batch(ffmpeg, path, starts) -> bytes:
    """⭐ §23.208：N 个 1.2s 复核小窗合**一个** ffmpeg 进程 ⇒ 恰好 N×REFINE_BATCH_FRAMES 帧灰度。

    多输入（每个 `-ss {start} -t 1.22` 多读 0.02s）→ 每输入 fps=30 + scale +
    `trim=duration=1.2`（30fps × 1.2s = 恰好 36 帧，不受抽帧对齐抖动影响）→ concat。
    ⛔ 一个输入一个 `-ss`：concat 前各窗互不串扰（快切连发时邻刀进不了别人的窗）。
    """
    full_s = REFINE_WINDOW_S * 2.0
    cmd = [ffmpeg, "-v", "error"]
    for s in starts:
        cmd += ["-ss", f"{s:.3f}", "-t", f"{full_s + 0.02:.3f}", "-i", str(path)]
    parts = [f"[{i}:v]fps={REFINE_FPS:.3f},scale={SAMPLE_W}:{SAMPLE_H},"
             f"trim=duration={full_s:g}[w{i}]" for i in range(len(starts))]
    parts.append("".join(f"[w{i}]" for i in range(len(starts)))
                 + f"concat=n={len(starts)}:v=1:a=0[out]")
    return _run(cmd + ["-filter_complex", ";".join(parts), "-map", "[out]",
                       "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"])


def beat_alignment(cuts, onsets, tol_ms=ALIGN_TOLERANCE_MS, spans=None) -> dict:
    """切点-节拍对齐（**样片自己的音轨**）⇒ 对齐率 + 中位偏差 ms（纯函数，可单测）。

    ⛔ 口径写在产出里（`tolerance_ms`）：容差是**定的**，不是"算出来刚好"的 ——
       容差一藏，对齐率就成了一个不可复核的数。
    ⭐ 有跨度的转场（渐变叠化/闪白）按**区间**比：onset 落在这个区间里就算偏差 0
       —— 一次 1 秒的叠化里"哪一帧算切点"本来就说不清（⛔ 拿中点去比会凭空扣分）。
    ⛔ 没有 onset（无音轨 / 近乎全静音）⇒ **如实给 `rate=None` + reason**，⛔ 不写 0%。
    """
    np = _numpy()
    cuts = [float(c) for c in (cuts or [])]
    onsets = [float(o) for o in (onsets or [])]
    spans = list(spans or [])
    if not cuts:
        return {"rate": None, "median_dev_ms": None, "count": 0, "tolerance_ms": tol_ms,
                "note": "没有切点 ⇒ 没得比"}
    if not onsets:
        return {"rate": None, "median_dev_ms": None, "count": len(cuts), "tolerance_ms": tol_ms,
                "note": "这支样片的音轨里**没测到 onset**（无音轨或近全静音）⇒ 对齐率不可得"}
    pairs, devs = [], []
    for i, c in enumerate(cuts):
        lo = hi = c
        if i < len(spans) and spans[i]:
            lo, hi = float(spans[i][0]), float(spans[i][1])
        o = min(onsets, key=lambda x: 0.0 if lo <= x <= hi else min(abs(x - lo), abs(x - hi)))
        if o < lo:
            dev = (o - lo) * 1000.0
        elif o > hi:
            dev = (o - hi) * 1000.0
        else:
            dev = 0.0
        devs.append(abs(dev))
        pairs.append({"cut_s": round(c, 2), "span_s": [round(lo, 2), round(hi, 2)],
                      "nearest_onset_s": round(o, 3), "dev_ms": int(round(dev))})
    aligned = sum(1 for d in devs if d <= tol_ms)
    return {
        "rate": round(aligned / len(devs), 3),
        "aligned": aligned, "count": len(devs), "tolerance_ms": tol_ms,
        "median_dev_ms": int(round(float(np.median(devs)))),
        "max_dev_ms": int(round(max(devs))),
        "onset_count": len(onsets),
        "pairs": pairs[:ALIGN_MAX_CUTS],
    }


def shot_stats(cuts, dur_s) -> dict:
    """段落（镜头）时长分布 = 相邻切点之间的间隔（含首尾两段）。"""
    np = _numpy()
    bounds = [0.0] + sorted(float(c) for c in (cuts or [])) + [float(dur_s or 0.0)]
    shots = [round(b - a, 2) for a, b in zip(bounds, bounds[1:]) if b - a > 0.01]
    if not shots:
        return {}
    return {"count": len(shots), "min_s": min(shots),
            "median_s": round(float(np.median(shots)), 2), "max_s": max(shots),
            "mean_s": round(sum(shots) / len(shots), 2)}


def busiest_window(cuts, dur_s, window_s=3.0) -> "dict | None":
    """最密的一段（"快剪记忆点"）：滑动 `window_s` 秒窗口里切点最多 ⇒ 返回窗口与刀数。"""
    cuts = sorted(float(c) for c in (cuts or []))
    if not cuts:
        return None
    best = None
    for c in cuts:
        n = sum(1 for x in cuts if c <= x < c + window_s)
        if best is None or n > best[0]:
            best = (n, c)
    return {"start_s": round(best[1], 2), "end_s": round(min(best[1] + window_s, dur_s), 2),
            "cuts": int(best[0]), "window_s": window_s}


def fast_slow_windows(motion, step) -> dict:
    """快/慢段划分 —— **复用既有阈值**（⛔ 不新发明）：
      · 快段 = 公开 `visual.highlights` 那套（`_highlight_windows` 的 ≥8/s + 相对档）
      · 慢段 = 运动 ≤ `aj_checks.MATERIAL_STILL_PER_S`（既有"近乎静止"常量）且 ≥1s 的游程
    """
    np = _numpy()
    out = {"fast_basis": f"运动 ≥ {HIGHLIGHT_MOTION}/s 且 ≥ 全片中位×{HIGHLIGHT_RELATIVE}（延伸 ≥{HIGHLIGHT_MIN_SECONDS}s）",
           "slow_basis": f"运动 ≤ {aj_checks.MATERIAL_STILL_PER_S}/s（既有『近乎静止』常量）持续 ≥1s"}
    if motion is None or motion.size == 0:
        return out
    slow, i, n = [], 0, int(motion.size)
    while i < n:
        if motion[i] > aj_checks.MATERIAL_STILL_PER_S:
            i += 1
            continue
        j = i
        while j + 1 < n and motion[j + 1] <= aj_checks.MATERIAL_STILL_PER_S:
            j += 1
        if (j - i + 1) * step >= 1.0:
            slow.append([round(i * step, 2), round((j + 1) * step, 2)])
        i = j + 1
    out["slow_windows"] = slow[:6]
    out["slow_count"] = len(slow)
    return out


def speed_change_hints(diff, step, content=None, times=None) -> dict:
    """速度变化**候选**（⚠️ 近似；⛔ 不给倍率 —— 从成片像素里**测不出**倍率）。

    只看"逐帧变化量的相对水平"：
      · 疑似慢放/近静止 = 连续 ≥0.8s 的逐帧帧差 ≤ 全片中位×0.4
      · 疑似快放/急促   = 连续 ≥0.8s 的逐帧帧差 ≥ 全片中位×2.5
    ⛔ 快摇/快切/降格都能造成同样的现象 ⇒ 画像里只给"候选 + 依据"，**不给结论**。
    ⭐ `content` = 逐帧"有没有内容"的布尔数组（密采样顺手就有）：基准中位数只在**两侧都有内容**的
       帧差上算，游程也只在有内容处判 —— ⛔ 否则黑头黑尾素材会把黑场当成"慢放"（那是空段不是慢镜）。
    ⭐ §23.208：`times` = 变步长帧时刻表 ⇒ 窗口时刻按真秒给；`times=None` 走 uniform 老口径。
    """
    np = _numpy()
    if diff is None or diff.size < 3:
        return {"note": "帧差不足 ⇒ 速度变化不可判"}
    valid = None
    if content is not None and len(content) >= diff.size + 1:
        valid = np.asarray(content[:diff.size + 1])
        valid = valid[:-1] & valid[1:]
    pool = diff[valid] if valid is not None and bool(valid.any()) else diff
    med = float(np.median(pool))
    if med <= 0.2:
        return {"note": "逐帧帧差中位数≈0（几乎静止的样片）⇒ 速度变化不可判", "median_diff": round(med, 2)}
    min_run = max(2, int(round(SPEED_MIN_SECONDS / max(step, 1e-6))))
    out = {"basis": f"逐帧帧差相对全片中位（{med:.2f}）：≤×{SPEED_SLOW_RATIO} 算慢、≥×{SPEED_FAST_RATIO} 算快，"
                    f"持续 ≥{SPEED_MIN_SECONDS}s",
           "median_diff": round(med, 2),
           "median_basis": ("只算**两侧都有内容**的帧差" if valid is not None else "全片所有帧差"),
           "note": "⚠️ 近似：只能给候选，⛔ 不给倍率（成片像素里没有变速参数）"}
    for tag, keep in (("slow", lambda v: v <= med * SPEED_SLOW_RATIO),
                      ("fast", lambda v: v >= med * SPEED_FAST_RATIO)):
        wins, i, n = [], 0, int(diff.size)
        while i < n:
            ok = bool(keep(diff[i])) and (valid is None or bool(valid[i]))
            if not ok:
                i += 1
                continue
            j = i
            while j + 1 < n and bool(keep(diff[j + 1])) and (valid is None or bool(valid[j + 1])):
                j += 1
            if (j - i + 1) >= min_run:
                if times is None:
                    wins.append([round(i * step, 2), round((j + 1) * step, 2)])
                else:
                    wins.append([round(times[i], 2), round(times[j + 1], 2)])
            i = j + 1
        out[tag + "_windows"] = wins[:6]
        out[tag + "_count"] = len(wins)
    return out


def bars_from_luma(luma) -> dict:
    """画幅黑边：**只在"有内容"的帧上**量四条边（⛔ 否则黑头黑尾素材会被自己的黑帧骗成"有黑边"）。"""
    np = _numpy()
    n, h, w = int(luma.shape[0]), int(luma.shape[1]), int(luma.shape[2])
    cw = max(1, int(round(w * SAMPLE_BAR_RATIO)))
    ch = max(1, int(round(h * SAMPLE_BAR_RATIO)))
    frame_mean = frame_means(luma)
    idx = [i for i in range(n) if float(frame_mean[i]) > SAMPLE_CONTENT_LUMA]
    out = {"content_frames": len(idx), "frames": n,
           "content_ratio": round(len(idx) / n, 3) if n else None,
           "strip_ratio": SAMPLE_BAR_RATIO}
    if len(idx) < 3:
        out["note"] = "有内容的帧不足 3 帧 ⇒ 黑边判不了（如实说，不猜）"
        return out
    sub = luma[idx].astype(np.float32)
    inner = sub[:, ch:h - ch, cw:w - cw]
    inner_mean = float(inner.mean()) if inner.size else 0.0
    strips = {"上": sub[:, :ch, :].mean(axis=(1, 2)), "下": sub[:, h - ch:, :].mean(axis=(1, 2)),
              "左": sub[:, :, :cw].mean(axis=(1, 2)), "右": sub[:, :, w - cw:].mean(axis=(1, 2))}
    bars = {}
    for name, col in strips.items():
        dark = float((col <= SAMPLE_BAR_DARK).mean())
        mean = float(col.mean())
        if dark >= SAMPLE_BAR_MAJORITY and mean + 10.0 < inner_mean:
            bars[name] = {"frames_dark": round(dark, 2), "mean_luma": round(mean, 1)}
    out["bars"] = bars
    out["inner_mean_luma"] = round(inner_mean, 1)
    out["note"] = ("有条状黑边：" + "、".join(bars)) if bars else "没测到条状黑边（四边都不是「纯黑条」）"
    return out


def bar_band_exclusion(frame_info, scale_h, scale_w) -> "dict | None":
    """⛔ 黑边带内不许算文字块 —— 从**同一张画像里已测到的黑边结论**推出要排除的条带。

    ⭐ §23.114 缺陷现场（用户真样片 `D:\\materials\\sample.mp4`）：底部黑边（实测「下：平均 luma 5.0、
       100% 的内容帧是黑的」）里那条**系统手势条/播放器界面条**被报成 2 次"文字块"，
       两次**列范围完全相同** [0.312, 0.706] ⇒ 真黑边被当成字。
    ⛔ 条带宽度 = 已测到的黑边探针宽 `SAMPLE_BAR_RATIO`（4%）**加** 1 个探针行
       （`TEXT_BAR_PAD_FRAC` = 1/90 ≈ 1.1%，因为探针只有 90 行分辨率）。
    ⛔ **不按"逐行变暗"往里扩张** —— 实测过：暗底白字的字幕行同样"很低很暗"
       （本机样片字幕行 dark 比例 0.53~0.56，与 0.6 的门槛只差一点）⇒ 扩张法会连真字幕
       一起吃掉 ✗。
    """
    bars = (frame_info or {}).get("bars") or {}
    if not bars:
        return None
    strip = float((frame_info or {}).get("strip_ratio") or SAMPLE_BAR_RATIO)
    frac = strip + TEXT_BAR_PAD_FRAC
    rows = []
    if "上" in bars:
        rows.append([0, max(1, int(round(frac * scale_h))) - 1])
    if "下" in bars:
        rows.append([scale_h - max(1, int(round(frac * scale_h))), scale_h - 1])
    cols = []
    if "左" in bars:
        cols.append([0, max(1, int(round(frac * scale_w))) - 1])
    if "右" in bars:
        cols.append([scale_w - max(1, int(round(frac * scale_w))), scale_w - 1])
    why = ("、".join(f"{k}：平均 luma {v['mean_luma']}·{int(v['frames_dark'] * 100)}% 的内容帧是黑的"
                    for k, v in sorted(bars.items())))
    return {"edges": sorted(bars), "rows": rows, "cols": cols,
            "row_frac": [[round((a) / scale_h, 3), round((b + 1) / scale_h, 3)] for a, b in rows],
            "col_frac": [[round((a) / scale_w, 3), round((b + 1) / scale_w, 3)] for a, b in cols],
            "why": (f"已测到的黑边（{why}）⇒ 该边最外 {strip * 100:.0f}% 条带"
                    f" + {TEXT_BAR_PAD_FRAC * 100:.1f}%（黑边探针 1 行）整体不参与文字块检测")}


def static_ring_stats(sums, sumsqs, n_frames, margin_frac=TEXT_UI_MARGIN_FRAC,
                      std_thr=TEXT_UI_STATIC_STD) -> "dict | None":
    """外圈 vs 内部的**逐像素时间标准差**统计（疑似录屏判据的原料，纯函数，可单测）。

    ⭐ 口径：对**有内容**的采样帧逐像素算时间标准差（`std ≤ TEXT_UI_STATIC_STD` ⇒ 这块像素
       "固定不动"）；"外圈" = 四边各 `margin_frac`；`ring_fixed_lit` = 外圈里
       **既固定又非黑**（`> SAMPLE_BAR_DARK`）的像素占比 ⇒ ⛔ 纯黑边不算界面。
    """
    np = _numpy()
    if not n_frames or sums is None or sumsqs is None:
        return None
    mean = sums / float(n_frames)
    var = np.maximum(sumsqs / float(n_frames) - mean * mean, 0.0)
    std = np.sqrt(var)
    hgt, wid = int(std.shape[0]), int(std.shape[1])
    mh = max(2, int(round(hgt * margin_frac)))
    mw = max(2, int(round(wid * margin_frac)))
    ring = np.zeros_like(std, dtype=bool)
    ring[:mh, :] = True
    ring[-mh:, :] = True
    ring[:, :mw] = True
    ring[:, -mw:] = True
    inner = ~ring
    if not int(inner.sum()) or not int(ring.sum()):
        return None
    fixed = std <= float(std_thr)
    lit = mean > SAMPLE_BAR_DARK
    return {"frames_used": int(n_frames), "sample_px": [wid, hgt],
            "margin_frac": margin_frac, "static_std": std_thr,
            "ring_fixed": round(float(fixed[ring].mean()), 3),
            "inner_fixed": round(float(fixed[inner].mean()), 3),
            "ring_fixed_lit": round(float((fixed & lit)[ring].sum()) / int(ring.sum()), 4),
            "ring_mean_luma": round(float(mean[ring].mean()), 1),
            "inner_mean_luma": round(float(mean[inner].mean()), 1)}


def screen_record_verdict(stats) -> "dict | None":
    """⭐ 疑似录屏（⛔ 判不出就**不写**，⛔ 不许猜）。

    ⭐ 三条判据同时成立才写（本机实测标定见档案 §23.114：真录屏样片 ①②③ 全中；
       本机 12 支非录屏样片**没有一支**同时满足三条）：
      ① `ring_fixed ≥ TEXT_UI_RING_FIXED` —— 画面外圈有一大片**固定不动**的像素；
      ② `ring_fixed ≥ TEXT_UI_RING_RATIO × inner_fixed` —— 内部明显更活（说明不是"整幅静止"）；
      ③ `ring_fixed_lit ≥ TEXT_UI_RING_LIT` —— 固定的那圈里**有非黑的内容**
         （状态栏/图标/按钮/界面条）⇒ ⛔ 纯黑边（普通信箱画幅）不算。
    ⚠️ §23.115：这三条**分不出**固定的那圈是"界面"还是"固定贴纸/水印/角标"（也可能只是
       **静止机位 + 静态背景**的实拍）⇒ 措辞与列举里都如实写清这一点，⛔ 三条判据与阈值一字未改。
    """
    if not stats:
        return None
    rf, ri = float(stats.get("ring_fixed") or 0.0), float(stats.get("inner_fixed") or 0.0)
    rfl = float(stats.get("ring_fixed_lit") or 0.0)
    if rf >= TEXT_UI_RING_FIXED and rf >= TEXT_UI_RING_RATIO * ri and rfl >= TEXT_UI_RING_LIT:
        return {"suspected": True, **stats,
                "why": (f"外圈（四边各 {int(round(stats['margin_frac'] * 100))}%）有 {rf * 100:.0f}% 的像素"
                        f"在全部 {stats['frames_used']} 个内容采样帧里**逐像素不变**"
                        f"（时间标准差 ≤ {stats['static_std']}），而内部只有 {ri * 100:.0f}% 不变"
                        f"（外圈是内部的 "
                        f"{(rf / ri if ri else float('inf')):.1f} 倍）；固定的外圈里有 "
                        f"{rfl * 100:.1f}% 是**非黑**内容（外圈平均 luma "
                        f"{stats['ring_mean_luma']} vs 内部 {stats['inner_mean_luma']}）"
                        f"⇒ 画面外圈钉着一块带内容的固定物，里面有在动的东西"
                        f"（⚠️ 它可能是界面/边框，也可能是**固定贴纸/水印/角标** —— "
                        f"⛔ 这三条判据分不出是哪一种，见下面的建议）"),
                "advice": ("这支样片**疑似录屏** ⇒ 外圈那块「逐像素固定 + 带内容」的东西"
                           "**可能是好几种**（⛔ 探针分不出是哪一种）：① **播放器 / 应用界面**"
                           "（状态栏 / 计时器 / 手势条 / 按钮）；② **固定贴纸 / 水印 / 角标 / 台标**"
                           "—— 注意：本机地面真值就有一例：真样片右上角那块固定文字，用户人工确认是"
                           "**文字贴纸**，⛔ 不是界面；③ **静止机位 + 静态背景**的实拍"
                           "（画面本身就不动，外圈只是「显得更静止」）⇒ 同款时**先自己确认那一块"
                           "到底是什么**：界面 / 水印**别当成花字或字幕**去模仿，真贴纸 / 花字"
                           "**也别当成界面剔掉**"),
                "not_a_verdict": ("⚠️ 这是**疑似**（只凭像素）：静止机位 + 静态背景的实拍、"
                                  "或「整幅静止、只是外圈更静止」的素材也可能命中；那一块固定的内容"
                                  "也可能**只是贴纸 / 水印 / 角标**（不一定真是界面）"
                                  " ⇒ **请你自己确认它是哪一种**")}
    return None


def audio_decode_recheck(path, decoded_s) -> dict:
    """⭐ §23.114 异常①的**复核**：**不带 `-t` 上限**再解一次 PCM，比较长度。

    ⛔ 只读、只用一次既有 `_run()`（剪映自带 ffmpeg）；⛔ 只在"音轨覆盖短于画面且**没到**
       `BEAT_MAX_SECONDS` 上限"这个异常分支里跑（那时片长 ≤ 120s ⇒ PCM ≤ 10.6 MB，可承受）。
    ⭐ 判据：两次长度相同 ⇒ 与上限/抓取逻辑**无关**，是这支文件音轨自身的可解码长度；
       不带上限更长 ⇒ 是**上限/复用逻辑**的问题（如实标注，⛔ 不擅自改既有行为）。
    """
    ffmpeg = jianying_ffmpeg()
    raw = _run([ffmpeg, "-v", "error", "-i", str(path), "-f", "f32le", "-ac", "1",
                "-ar", str(BEAT_RATE), "pipe:1"])
    sec = round(len(raw) / 4.0 / BEAT_RATE, 3)
    return {"no_cap_seconds": sec, "decoded_with_cap_seconds": round(float(decoded_s or 0.0), 3),
            "same_as_capped": abs(sec - float(decoded_s or 0.0)) <= 0.05,
            "bytes": len(raw)}


def coarse_dilution(width, height) -> dict:
    """粗曲线 pass 的**面积摊薄**：`pad` 到 `CURVE_W×CURVE_H` 后内容只占多少面积。

    ⭐ §23.114 异常②：粗口径（`probe_curve`，1 fps · 保留宽高比 + pad）在**竖屏**素材上
       内容只占 `40×90 = 25%`（576×1280）⇒ 帧差被摊薄 ≈4 倍 ⇒ `_cuts()` 的绝对门槛
       `CUT_MIN_ABS=25` 过不去（实测：真切点的粗口径帧差 7.85/6.02/16.14/16.30/8.49 全部 < 25）。
    ⛔ 这是**既有已验收口径**（喂 `aj-facts.json` 与节奏判据）⇒ 只如实写清，⛔ 一个常量都不动。
    """
    sc = min(CURVE_W / max(int(width), 1), CURVE_H / max(int(height), 1))
    iw = max(1, int(round(int(width) * sc)))
    ih = max(1, int(round(int(height) * sc)))
    frac = iw * ih / float(CURVE_W * CURVE_H)
    return {"content_px": [iw, ih], "area_frac": round(frac, 3),
            "dilution": round(1.0 / frac, 2) if frac else None,
            "why": (f"`scale={CURVE_W}:{CURVE_H}:force_original_aspect_ratio=decrease,pad` ⇒ "
                    f"{int(width)}x{int(height)} 的内容只占 {iw}x{ih}（{frac * 100:.0f}% 面积）"
                    f"⇒ 帧差被摊薄约 {round(1.0 / frac, 2) if frac else 0} 倍")}


def tone_family(brightness, contrast, saturation, rb_ratio) -> dict:
    """调性 → **家族**（纯函数，可单测）。亮度/对比/色偏/饱和四项 ⇒ 一个主族 + 全部描述词。

    ⚠️ 分档阈值是本机 11 支样片实测标定的**临时值**（§23.112 实测表），⛔ 不是普适结论。
    ⛔ 只说像素层面能分辨的家族（暖调/冷调/中性 · 高对比/低对比 · 高饱和/低饱和 · 暗调/高亮），
       ⛔ 不说"用了哪个滤镜"（那是不可得项）；`closest_jianying_family` 只是**选族起点**，
       依据是 `references/tone-families.md` 的五个族名，⛔ 不是判定结果。
    """
    words = []
    if rb_ratio is None:
        tint = "未知"
    elif rb_ratio >= TONE_TINT_RATIO:
        tint, _ = "暖调", words.append("暖调")
    elif rb_ratio <= 1.0 / TONE_TINT_RATIO:
        tint, _ = "冷调", words.append("冷调")
    else:
        tint = "中性"
    if brightness is None:
        level = "未知"
    elif brightness <= aj_checks.MATERIAL_DARK:
        level, _ = "暗调", words.append("暗调")
    elif brightness >= aj_checks.MATERIAL_BLOWN:
        level, _ = "高亮", words.append("高亮")
    else:
        level = "正常亮度"
    if contrast is not None:
        if contrast >= TONE_CONTRAST_HIGH:
            words.append("高对比")
        elif contrast <= TONE_CONTRAST_LOW:
            words.append("低对比")
    if saturation is not None:
        if saturation >= TONE_SAT_HIGH:
            words.append("高饱和")
        elif saturation <= TONE_SAT_LOW:
            words.append("低饱和")
    # 主族：按"最抢眼"的优先级取一个（⛔ 只有一个主族 —— 族表纪律：先选一个族再在族内挑）
    if "高亮" in words:
        main = "高亮过曝"
    elif "暗调" in words:
        main = "暗调"
    elif "高饱和" in words:
        main = "高饱和" + ("暖调" if tint == "暖调" else "冷调" if tint == "冷调" else "中性")
    elif "低饱和" in words:
        main = "低饱和" + ("（偏冷）" if tint == "冷调" else "")
    elif "高对比" in words:
        main = "高对比" + ("暖调" if tint == "暖调" else "冷调" if tint == "冷调" else "中性")
    elif "低对比" in words:
        main = "低对比（平）"
    else:
        main = "中性自然"
    hint = {"暖调": "温暖治愈", "冷调": "冷科技"}.get(tint)
    if hint is None and "高对比" in words:
        hint = "高能冲击"
    if hint is None and "低饱和" in words:
        hint = "电影情绪"
    return {"main": main, "words": words, "tint": tint, "level": level,
            "basis": (f"亮度 {brightness}（≤{aj_checks.MATERIAL_DARK} 暗调 / ≥{aj_checks.MATERIAL_BLOWN} 高亮）｜"
                      f"对比 {contrast}（≥{TONE_CONTRAST_HIGH} 高 / ≤{TONE_CONTRAST_LOW} 低）｜"
                      f"饱和 {saturation}（≥{TONE_SAT_HIGH} 高 / ≤{TONE_SAT_LOW} 低）｜"
                      f"R/B {rb_ratio}（≥{TONE_TINT_RATIO} 暖 / ≤{round(1 / TONE_TINT_RATIO, 3)} 冷）")
            if None not in (brightness, contrast, saturation, rb_ratio) else
            "有指标没测出来（内容帧太少）⇒ 只看测到的那几项",
            "closest_jianying_family": hint,
            "closest_note": "⛔ 不是判定结果：只是照 tone-families.md 的五个族名给你的**选族起点**"}


def text_block_scan(mask, lo_h, hi_h, blank=None) -> "dict | None":
    """在**整幅掩码**上做行向"最大子和"搜索 ⇒ 最像"一行字"的那一块（纯函数，可单测）。

    ⛔ 本函数**只**看"边缘密度在空间上的形状"，⛔ 一个字符都不读（未做 OCR）。
    ⭐ 行带用**最大子和**（在 `[lo_h, hi_h]` 行高窗口里挑密度最高的一段）—— ⛔ 不用
       "连续超阈值游程"：字的行密度是中间高、笔画间有低谷（实测：真字幕用游程法只截到 **1 行**，
       而真正的字高是 24 行）⇒ 游程法会把整行字的行带截断，再被"块高"判据误杀。
    ⭐ `blank` = 已经报过的行区间（逐块抑制用）：把这些行密度抹成 0，⛔ 免得同一块被报两次。
    ⛔ §23.114：除"搜索范围"与 `lo_h/hi_h` 由调用方给之外，判据（行密度下限 `TEXT_ROW_MIN`、
       中位地板 `TEXT_ROW_FLOOR_FACTOR`、列阈值 `TEXT_COL_FACTOR`、最小宽度、最小填充、
       列段空隙 `TEXT_COL_GAP_RATIO`）**与 §23.112 一字未改**。
    ⛔ §23.114 试过又**撤回**的一条：被判"不是字"时也回传行窗口、让多块搜索"跳过这一带再找下一带"。
       撤回了 —— 实测它会在 `known.mp4`（**已知没字**的片子）上报出一块 4 行的窄条
       （`box [88,91,322,479]`）⇒ 等于**变相放宽**（⛔ 用户红线：判据一条不许放宽）。
       代价：若某帧里"最密的一带"恰好是被否的纹理，该帧其它文字会被闷掉（如实记账，⛔ 不掩盖）。
    """
    np = _numpy()
    hgt, wid = int(mask.shape[0]), int(mask.shape[1])
    if hgt < 5 or wid < 16:
        return None
    rows = mask.mean(axis=1)
    pad = np.concatenate([[rows[0]], rows, [rows[-1]]])
    smooth = (pad[:-2] + pad[1:-1] + pad[2:]) / 3.0
    if blank:
        smooth = smooth.copy()
        for a, b in blank:
            smooth[max(0, a):min(hgt, b + 1)] = 0.0
    lo = max(3, int(lo_h))
    hi = min(hgt, max(lo, int(hi_h)))
    csum = np.concatenate([[0.0], np.cumsum(smooth)])
    best = None
    for h in range(lo, hi + 1):
        win = csum[h:] - csum[:-h]
        r0 = int(np.argmax(win))
        if best is None or float(win[r0]) > best[0]:
            best = (float(win[r0]), r0, r0 + h - 1)
    if best is None:
        return None
    r0, r1 = best[1], best[2]
    mean_in = float(rows[r0:r1 + 1].mean())
    base = float(np.median(rows))
    if mean_in < TEXT_ROW_MIN or mean_in < TEXT_ROW_FLOOR_FACTOR * base:
        return None                       # 这一带不比全幅中位密 ⇒ 不是一行字
    cols = mask[r0:r1 + 1].mean(axis=0)
    cthr = max(float(cols.mean()) * TEXT_COL_FACTOR, TEXT_ROW_MIN)
    idx = np.nonzero(cols >= cthr)[0]
    if idx.size == 0:
        return None
    # ⭐ §23.114：列范围 = **最宽的一段「连成一片」的列**（列间空隙 ≤ `TEXT_COL_GAP_RATIO`×宽
    #    才算同一段）。⛔ 不再用 first..last（旧口径）：实测用户真样片 t=3 帧，
    #    first..last 把画面右缘那条**孤立**的竖直边缘并进同一个框 ⇒ 框宽 0.44→0.73、
    #    块内填充率 0.174→0.128 掉到 `TEXT_MIN_FILL` 以下 ⇒ **真字幕被误杀**。
    #    ⚠️ 这是把**框收紧**（⛔ 判据阈值一个都没动）：散乱纹理的"最宽一段"更窄 ⇒
    #    更容易被 `TEXT_MIN_WIDTH_RATIO` 挡掉（是收紧，不是放宽）。
    gap = max(1, int(round(TEXT_COL_GAP_RATIO * wid)))
    runs = []
    a = prev = int(idx[0])
    for v in idx[1:]:
        v = int(v)
        if v - prev - 1 <= gap:
            prev = v
        else:
            runs.append((a, prev))
            a = prev = v
    runs.append((a, prev))
    c0, c1 = max(runs, key=lambda ab: (ab[1] - ab[0], -ab[0]))   # 最宽的一段（同宽取靠左）
    if (c1 - c0 + 1) < TEXT_MIN_WIDTH_RATIO * wid:
        return None                       # 太窄 ⇒ 不是"一行字"
    fill = float(mask[r0:r1 + 1, c0:c1 + 1].mean())
    if fill < TEXT_MIN_FILL:
        return None                       # 框里几乎没有笔画 ⇒ 是"一片纹理"，不是字
    return {"box": (r0, r1, c0, c1), "fill": fill}


def text_block_box(mask) -> "tuple[int, int, int, int] | None":
    """一帧里最像"一行字"的块 `(r0, r1, c0, c1)`；不像就 None（纯函数，可单测）。

    ⚠️ 这是**单块/按"带"给高度窗口**的老口径（高度窗口 = 掩码高的 5%~45%），
       §23.114 起画像走的是 `text_blocks_in_frame()`（全画面、画幅比例窗口、可多块）。
       两者共用同一个 `text_block_scan()` ⇒ 判据只有一份。
    """
    hgt = int(mask.shape[0])
    got = text_block_scan(mask, round(TEXT_MIN_HEIGHT_RATIO * hgt),
                          round(TEXT_MAX_HEIGHT_RATIO * hgt))
    return got["box"] if got else None


def text_blocks_in_frame(mask, max_blocks=TEXT_MAX_BLOCKS) -> "list[dict]":
    """⭐ §23.114：**全画面**里最多找 `max_blocks` 块像字的像素块（纯函数，可单测）。

    ⛔ 只判"有没有一块像字的像素块 / 出现在哪 / 一帧里几块"，⛔ 内容一个字都不读。
    ⭐ 高度窗口按**画幅比例**给：`TEXT_MIN_HEIGHT_FRAC=0.015` ~ `TEXT_MAX_HEIGHT_FRAC=0.135`
       ⇒ 与旧「底部 30% 安全区」里的 5%~45% 是**同一批像素尺度**（⛔ 判据没放宽）。
    ⭐ 多块 = 逐块做**行向非极大抑制**：报出一块后把它占的行带（±`TEXT_BLOCK_GAP_FRAC`）抹掉再找
       ⇒ 上/中/下同时有字的帧不会只报一块（用户实测口径：非底部也有很多字幕）。
    """
    hgt = int(mask.shape[0])
    lo = round(TEXT_MIN_HEIGHT_FRAC * hgt)
    hi = round(TEXT_MAX_HEIGHT_FRAC * hgt)
    gap = max(1, int(round(TEXT_BLOCK_GAP_FRAC * hgt)))
    out, blank = [], []
    for _ in range(max(1, int(max_blocks))):
        got = text_block_scan(mask, lo, hi, blank=blank)
        if not got:
            break
        r0, r1, c0, c1 = got["box"]
        out.append({"box": [r0, r1, c0, c1], "fill": round(got["fill"], 3),
                    "band_rows": r1 - r0 + 1, "band_cols": c1 - c0 + 1})
        blank.append((r0 - gap, r1 + gap))
    return out


def block_signature(mask, box, rows=6, cols=12):
    """块的**粗略签名**（降采样后的 bool 网格）⇒ 相邻秒比 IoU 判"还是不是那一块"。"""
    np = _numpy()
    r0, r1, c0, c1 = box
    sub = mask[r0:r1 + 1, c0:c1 + 1]
    if sub.size == 0:
        return None
    hh = max(1, sub.shape[0] // rows)
    ww = max(1, sub.shape[1] // cols)
    grid = []
    for i in range(rows):
        for j in range(cols):
            cell = sub[i * hh:(i + 1) * hh, j * ww:(j + 1) * ww]
            grid.append(bool(cell.size and cell.mean() >= 0.4))
    return grid


def signature_iou(a, b) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    inter = sum(1 for x, y in zip(a, b) if x and y)
    union = sum(1 for x, y in zip(a, b) if x or y)
    return (inter / union) if union else 0.0


def text_position_name(r0, r1, hgt) -> str:
    """文字块的**位置归类**：按块行**中心**的归一化纵向位置分「上 / 中 / 下」三分带。

    ⭐ §23.114 用户实测口径：非底部的位置也有很多字幕 ⇒ 位置必须写清（这里只给**带名**，
       精确到归一化行/列区间的字段是 `frame_row_frac` / `frame_col_frac`）。
    """
    c = (int(r0) + int(r1) + 1) / 2.0 / max(int(hgt), 1)
    return "上" if c < 1.0 / 3.0 else ("中" if c < 2.0 / 3.0 else "下")


def text_place_kind(block) -> dict:
    """类型倾向的**位置维度**（纯函数，可单测）：**角标位** / **上带** / **中下带**。

    ⭐ §23.115：`角标位` = 块行中心 ≤ `TEXT_LEAN_CORNER_ROW`（画幅高的 1/6，贴顶端）**且**块列区间
       贴到画面外圈（`TEXT_UI_MARGIN_FRAC`，与「疑似录屏」的「外圈」是同一个口径）⇒ 字幕几乎不坐
       这个位置 ⇒ 投 `TEXT_LEAN_W_CORNER` 票；其余**上带**投 1 票（§23.114 实测非底部也有很多字幕，
       上带本身不算强证据）；**中/下带**投字幕 1 票。⛔ 只看位置，⛔ 一个字符都不读。
    """
    c = float(block.get("center_frac") or 0.0)
    colf = list(block.get("frame_col_frac") or [0.0, 0.0])
    col0, col1 = float(colf[0]), float(colf[-1])
    edge = (col0 <= TEXT_UI_MARGIN_FRAC) or (col1 >= 1.0 - TEXT_UI_MARGIN_FRAC)
    if c <= TEXT_LEAN_CORNER_ROW and edge:
        return {"kind": "角标位", "vote": TEXT_LEAN_NAME_STICKER, "weight": TEXT_LEAN_W_CORNER,
                "measured": f"角标位（行中心 {round(c, 3)}；列 {round(col0, 3)}~{round(col1, 3)}）",
                "why": (f"块行中心 ≤ `TEXT_LEAN_CORNER_ROW={TEXT_LEAN_CORNER_ROW}`（画幅高 1/6，"
                        f"贴顶端）且列贴到外圈（`TEXT_UI_MARGIN_FRAC={TEXT_UI_MARGIN_FRAC}`）"
                        f"⇒ 像**固定的**贴纸/花字/水印/角标（字幕几乎不坐这里）"
                        f"⇒ 投 {TEXT_LEAN_W_CORNER} 票")}
    if c < 1.0 / 3.0:
        return {"kind": "上带", "vote": TEXT_LEAN_NAME_STICKER, "weight": TEXT_LEAN_W_PLAIN,
                "measured": f"上带（行中心 {round(c, 3)}，没贴到角标位）",
                "why": "上带 ⇒ 更像贴纸/花字（⚠️ 但 §23.114 实测字幕也可能在上带 ⇒ 只投 1 票）"}
    return {"kind": "中下带", "vote": TEXT_LEAN_NAME_SUBTITLE, "weight": TEXT_LEAN_W_PLAIN,
            "measured": f"中下带（行中心 {round(c, 3)}）",
            "why": "中/下带 ⇒ 更像字幕（字幕的常规落点）"}


def text_same_place(a, b) -> bool:
    """两块是不是「**同一处**」：行带重合 **且** 列区间重合都 ≥ `TEXT_LEAN_OVERLAP`（0.5）。

    ⛔ 0.5 这个重合下限与 `text_runs_multi()` 判"还是那块"的行带重合是**同一个口径**（不另立尺度）。
    """
    ra, rb = list(a.get("frame_row_frac") or [0, 0]), list(b.get("frame_row_frac") or [0, 0])
    ca, cb = list(a.get("frame_col_frac") or [0, 0]), list(b.get("frame_col_frac") or [0, 0])

    def _cover(p, q):
        lo, hi = max(float(p[0]), float(q[0])), min(float(p[-1]), float(q[-1]))
        span = max(float(p[-1]) - float(p[0]), float(q[-1]) - float(q[0]))
        return (hi - lo) / span if span > 0 and hi > lo else 0.0

    return _cover(ra, rb) >= TEXT_LEAN_OVERLAP and _cover(ca, cb) >= TEXT_LEAN_OVERLAP


def text_type_lean(block, single=False, long_boxes=()) -> dict:
    """⭐ §23.115 一条文字块的**类型倾向**（纯函数，可单测）：三维度各投一票。

    ① **停留时长**：≥ `TEXT_LEAN_LONG_S`（4.0s）⇒ 贴纸/花字；≤ `TEXT_LEAN_SHORT_S`（2.0s）⇒ 字幕；
       中间不投票（贴纸与字幕都可能停 2~4s ⇒ 如实不猜）。
    ② **位置**：见 `text_place_kind()`（角标位 `TEXT_LEAN_W_CORNER` 票 / 上带 1 票 / 中下带字幕 1 票）。
    ③ **签名稳定性**：被打成**孤点**（采样数不够 `TEXT_MIN_RUN_SAMPLES` ⇒ 判据一字未改）⇒ 字幕
       （相邻秒签名 IoU 不到 `TEXT_STABLE_IOU` = 逐秒换字的典型形态）；连续
       ≥ `TEXT_LEAN_STABLE_SAMPLES` 个采样都稳 ⇒ 贴纸/花字；中间不投票。
    ⛔ 票数平手 或 双方都没票 ⇒ `TEXT_LEAN_NAME_UNSURE`（判不准）—— 如实写，⛔ 不许硬凑。
    ⭐ `long_boxes`：传"长块"（采样数 ≥ `TEXT_LEAN_STABLE_SAMPLES` 的出现段）进来时，若本条是孤点且
       位置与某个长块重合 ⇒ 只**附一句说明**（很可能是同一件固定物被检测断续），⛔ **不改投票**
       （`single` 也⛔ 不因此改判）—— 这是"如实记账"，不是放宽判据。
    """
    secs = float(block.get("seconds") or 0.0)
    n = int(block.get("samples") or 0)
    ev = []
    # ① 停留时长
    if secs >= TEXT_LEAN_LONG_S:
        ev.append({"dim": "停留时长", "measured": f"{secs}s（连续 {n} 个 1 秒采样）",
                   "vote": TEXT_LEAN_NAME_STICKER, "weight": TEXT_LEAN_W_PLAIN,
                   "why": f"停留 ≥ {TEXT_LEAN_LONG_S}s ⇒ 一块字钉在画面上这么久 ⇒ 像固定的贴纸/花字"})
    elif secs <= TEXT_LEAN_SHORT_S:
        ev.append({"dim": "停留时长", "measured": f"{secs}s（{n} 个 1 秒采样）",
                   "vote": TEXT_LEAN_NAME_SUBTITLE, "weight": TEXT_LEAN_W_PLAIN,
                   "why": f"停留 ≤ {TEXT_LEAN_SHORT_S}s ⇒ 更像逐秒换字的字幕（一条字幕本来就 1~2s）"})
    else:
        ev.append({"dim": "停留时长", "measured": f"{secs}s（连续 {n} 个 1 秒采样）",
                   "vote": None, "weight": 0,
                   "why": (f"{TEXT_LEAN_SHORT_S}s < 停留 {secs}s < {TEXT_LEAN_LONG_S}s ⇒ 贴纸与字幕"
                           f"都可能停这么久 ⇒ 这一维**不投票**")})
    # ② 位置
    pl = text_place_kind(block)
    ev.append({"dim": "位置", "measured": pl["measured"],
               "vote": pl["vote"], "weight": pl["weight"], "why": pl["why"]})
    # ③ 签名稳定性
    if n < TEXT_MIN_RUN_SAMPLES:
        ev.append({"dim": "签名稳定性",
                   "measured": f"孤点（只出现 {n} 个 1 秒采样）",
                   "vote": TEXT_LEAN_NAME_SUBTITLE, "weight": TEXT_LEAN_W_PLAIN,
                   "why": (f"只出现 {n} 个 1 秒采样 ⇒ 按既有口径"
                           f"（`TEXT_MIN_RUN_SAMPLES={TEXT_MIN_RUN_SAMPLES}`）算**孤点**："
                           f"相邻秒的块签名 IoU 不到 `TEXT_STABLE_IOU={TEXT_STABLE_IOU}` "
                           f"（判据一字未改）⇒ **逐秒换字**的典型形态 ⇒ 像字幕")})
    elif n >= TEXT_LEAN_STABLE_SAMPLES:
        ev.append({"dim": "签名稳定性", "measured": f"连续 {n} 个采样签名都稳",
                   "vote": TEXT_LEAN_NAME_STICKER, "weight": TEXT_LEAN_W_PLAIN,
                   "why": (f"连续 ≥ {TEXT_LEAN_STABLE_SAMPLES} 个采样块签名 IoU 都 ≥ "
                           f"`TEXT_STABLE_IOU={TEXT_STABLE_IOU}` ⇒ 一直是同一块 ⇒ 像固定物")})
    else:
        ev.append({"dim": "签名稳定性", "measured": f"连续 {n} 个采样签名都稳（不够 "
                                                    f"{TEXT_LEAN_STABLE_SAMPLES} 个）",
                   "vote": None, "weight": 0,
                   "why": (f"稳是稳，但没到 {TEXT_LEAN_STABLE_SAMPLES} 个采样 "
                           f"⇒ 这一维**不投票**")})
    score = {TEXT_LEAN_NAME_STICKER: 0, TEXT_LEAN_NAME_SUBTITLE: 0}
    for e in ev:
        if e["vote"] in score:
            score[e["vote"]] += int(e["weight"] or 0)
    st, sb = score[TEXT_LEAN_NAME_STICKER], score[TEXT_LEAN_NAME_SUBTITLE]
    if st > sb:
        lean = TEXT_LEAN_NAME_STICKER
    elif sb > st:
        lean = TEXT_LEAN_NAME_SUBTITLE
    else:
        lean = TEXT_LEAN_NAME_UNSURE
    why = (f"三维度加权投票 {st}:{sb} ⇒ {lean}"
           + ("（平手 ⇒ 如实写判不准，⛔ 不硬凑）" if st == sb else ""))
    out = {"lean": lean, "score": {TEXT_LEAN_NAME_STICKER: st, TEXT_LEAN_NAME_SUBTITLE: sb},
           "position_kind": pl["kind"], "evidence": ev, "why": why,
           "not_a_verdict": TEXT_LEAN_NOT_A_VERDICT}
    if single and long_boxes:
        hits = [b for b in long_boxes if text_same_place(block, b)]
        if hits:
            out["same_place_elsewhere"] = (
                f"同一位置另有 {len(hits)} 段长块（"
                + "、".join(f"{b.get('start_s')}~{b.get('end_s')}s" for b in hits[:3])
                + f"）⇒ 很可能是**同一件固定物**被检测断续（⛔ 但本条只看到 {n} 个采样"
                  f" ⇒ 投票照旧，⛔ 不因此改判）")
    return out


def text_human_truth_hits(block) -> "list[dict]":
    """命中**用户亲手确认**的地面真值就回传（⭐ 只用于**标注**，⛔ 不参与投票：见 `TEXT_LEAN_HUMAN_TRUTH`）。

    ⛔ 判断依据是**量出来的**行/列归一化区间与真值的差 ≤ `tolerance`（⛔ 不是文件名/片名 —— 
       探针不认识"哪支片"），因此它只会落在真正量到那一处的块上。
    """
    rf = list(block.get("frame_row_frac") or [])
    cf = list(block.get("frame_col_frac") or [])
    if len(rf) != 2 or len(cf) != 2:
        return []
    hits = []
    for t in TEXT_LEAN_HUMAN_TRUTH:
        tol = float(t["tolerance"])
        if (all(abs(float(a) - float(b)) <= tol for a, b in zip(rf, t["row_frac"]))
                and all(abs(float(a) - float(b)) <= tol for a, b in zip(cf, t["col_frac"]))):
            hits.append(t)
    return hits


def text_lean_inline(lean) -> str:
    """把一条块的类型倾向折成**一行**依据（人读版用；维度→票 一目了然）。"""
    if not lean:
        return ""
    sc = lean.get("score") or {}
    parts = []
    for e in lean.get("evidence") or []:
        parts.append(f"{e.get('dim')} {e.get('measured')}→{e.get('vote') or '不投票'}")
    return (f"票 {sc.get(TEXT_LEAN_NAME_STICKER, 0)}:{sc.get(TEXT_LEAN_NAME_SUBTITLE, 0)}；"
            + " · ".join(parts))


def text_lean_overview(blocks) -> dict:
    """把**所有**文字块（出现段 + 孤点）的类型倾向汇总（纯函数，可单测）。

    ⭐ 总体倾向按「**处**」给（不只是按块）：贴纸/花字倾向的块里，位置重合的**合并成 1 处**
       （`text_same_place()`）⇒ 用户口径「本片更像：贴纸 1 处 + 字幕若干」。
    """
    counts = {TEXT_LEAN_NAME_STICKER: 0, TEXT_LEAN_NAME_SUBTITLE: 0, TEXT_LEAN_NAME_UNSURE: 0}
    for b in blocks:
        k = (b.get("type_lean") or {}).get("lean")
        if k in counts:
            counts[k] += 1
    sticker = [b for b in blocks if (b.get("type_lean") or {}).get("lean") == TEXT_LEAN_NAME_STICKER]
    clusters = []
    for b in sticker:
        for c in clusters:
            if text_same_place(c[0], b):
                c.append(b)
                break
        else:
            clusters.append([b])
    places = []
    for c in clusters:
        places.append({
            "row_frac": [round(min(float(x["frame_row_frac"][0]) for x in c), 3),
                         round(max(float(x["frame_row_frac"][1]) for x in c), 3)],
            "col_frac": [round(min(float(x["frame_col_frac"][0]) for x in c), 3),
                         round(max(float(x["frame_col_frac"][1]) for x in c), 3)],
            "blocks": len(c), "seconds_each": [x.get("seconds") for x in c],
            "span_s": [min(float(x.get("start_s") or 0) for x in c),
                       max(float(x.get("end_s") or 0) for x in c)]})
    # ⭐ 命中人类地面真值的块（只用来**标注**：探针的倾向是三维度自己算的）
    confirmed = [b for b in blocks if b.get("human_confirmed")]
    summary = (f"本片更像：{TEXT_LEAN_NAME_STICKER} "
               + (f"{len(places)} 处（{counts[TEXT_LEAN_NAME_STICKER]} 段）" if places
                  else f"{counts[TEXT_LEAN_NAME_STICKER]} 段")
               + f" + {TEXT_LEAN_NAME_SUBTITLE} {counts[TEXT_LEAN_NAME_SUBTITLE]} 段"
               + f" + {TEXT_LEAN_NAME_UNSURE} {counts[TEXT_LEAN_NAME_UNSURE]} 段"
               + "（按**块**计；同一位置可能被拆成多段或孤点 ⇒ 贴纸那一栏同时给了「处」）")
    return {"rule": (f"三维度加权投票（⛔ 未做 OCR ⇒ 只给**倾向**，⛔ 不是判定）："
                     f"① 停留时长 ≥ {TEXT_LEAN_LONG_S}s ⇒ 贴纸/花字 / ≤ {TEXT_LEAN_SHORT_S}s ⇒ 字幕"
                     f"（中间不投票）；"
                     f"② 位置 角标位（行中心 ≤ {TEXT_LEAN_CORNER_ROW} 且列贴外圈 "
                     f"≤ {TEXT_UI_MARGIN_FRAC}）⇒ 贴纸/花字（{TEXT_LEAN_W_CORNER} 票）/ 上带 ⇒ "
                     f"贴纸/花字（1 票）/ 中下带 ⇒ 字幕（1 票）；"
                     f"③ 签名稳定性 孤点（不够 `TEXT_MIN_RUN_SAMPLES={TEXT_MIN_RUN_SAMPLES}` 个采样）"
                     f" ⇒ 字幕 / 连续 ≥ {TEXT_LEAN_STABLE_SAMPLES} 个采样都稳"
                     f"（`TEXT_STABLE_IOU={TEXT_STABLE_IOU}`）⇒ 贴纸/花字；"
                     f"⛔ 票数平手或双方无票 ⇒ 判不准"),
            "counts": counts, "sticker_places": places, "summary": summary,
            "confirmed_blocks": len(confirmed),
            "human_truth": [{"row_frac": list(t["row_frac"]), "col_frac": list(t["col_frac"]),
                             "what": t["what"], "note": t["note"],
                             "matched_blocks": len(confirmed)} for t in TEXT_LEAN_HUMAN_TRUTH],
            "who_confirmed": "⚠️ 上面那条是**用户亲手确认**的地面真值（人的确认），⛔ 不是探针判定",
            "not_a_verdict": TEXT_LEAN_NOT_A_VERDICT}


def text_runs_multi(frames, fps=1.0, sub_threshold=None) -> "list[dict]":
    """**逐帧块表** → 文字块**出现段**（纯函数，可单测）：要求"块在 + 位置稳 + 形状稳"。

    `frames` = 每一帧的块表：`[{box, sig, fill}, …]`（一帧可以 0~`TEXT_MAX_BLOCKS` 块）。
    ⛔ 只判"有没有块 / 出现几次 / 每次多长 / 在哪"，⛔ 内容一个字都不读。
    ⭐ §23.114 的推广：判据（`TEXT_STABLE_IOU` 签名 IoU + 行带重合 ≥0.5 + `TEXT_MIN_RUN_SAMPLES`）
       与 §23.112 的单块版**一字未改**；差别只是"跟**本条 run 上一帧的那块**比"
       （单块版比的是"上一帧唯一的那块"，多块时那样比会跨块串味）。
    ⭐ `sub_threshold`：传一个 list 进来 ⇒ 把"只出现 `TEXT_MIN_RUN_SAMPLES-1` 个采样、按既有口径
       **不够算"出现一次"**"的孤点**如实回传**（⛔ 不改判据、⛔ 不丢数据）——
       实测场景：字幕**逐秒换字** ⇒ 签名 IoU 掉到 0.17~0.21 < `TEXT_STABLE_IOU` ⇒
       同一行字幕被打成 1 采样孤点（用户要的是"字幕在哪"，⛔ 不能因为换字就整段不报）。
    """
    open_runs, closed = [], []
    for i, blocks in enumerate(frames):
        matched = [False] * len(open_runs)
        for blk in blocks:
            box, sig = blk.get("box"), blk.get("sig")
            hit = None
            for k, run in enumerate(open_runs):
                if matched[k] or run["end_i"] != i - 1:
                    continue
                pbox, psig = run["boxes"][-1], run["sigs"][-1]
                overlap = min(pbox[1], box[1]) - max(pbox[0], box[0]) + 1
                span = max(pbox[1] - pbox[0], box[1] - box[0]) + 1
                if (sig and psig and signature_iou(sig, psig) >= TEXT_STABLE_IOU
                        and overlap > 0 and overlap / span >= 0.5):
                    hit = k
                    break
            if hit is None:
                open_runs.append({"start_i": i, "end_i": i, "boxes": [box], "sigs": [sig],
                                  "fills": [blk.get("fill") or 0.0]})
                matched.append(True)
            else:
                run = open_runs[hit]
                run["end_i"] = i
                run["boxes"].append(box)
                run["sigs"].append(sig)
                run["fills"].append(blk.get("fill") or 0.0)
        for k, run in enumerate(open_runs):
            if run["end_i"] != i:
                closed.append(run)
        open_runs = [r for r in open_runs if r["end_i"] == i]
    closed.extend(open_runs)
    out = []
    for r in closed:
        n = r["end_i"] - r["start_i"] + 1
        if n < TEXT_MIN_RUN_SAMPLES:
            # 只出现 1 个采样 ⇒ 按既有口径**不算"出现一次"**；如实回传给调用方（⛔ 不静默丢）
            if sub_threshold is not None:
                sub_threshold.append(_text_run_dict(r, fps))
            continue
        out.append(_text_run_dict(r, fps))
    out.sort(key=lambda b: (b["start_i"], b["box"][0]))
    return out


def _text_run_dict(r, fps) -> dict:
    """把一条 run 折成对外字典（均值框 + 中位填充率 + 起止秒）—— 单块/多块共用。"""
    n = r["end_i"] - r["start_i"] + 1
    boxes = r["boxes"]
    r0 = int(round(sum(b[0] for b in boxes) / len(boxes)))
    r1 = int(round(sum(b[1] for b in boxes) / len(boxes)))
    c0 = int(round(sum(b[2] for b in boxes) / len(boxes)))
    c1 = int(round(sum(b[3] for b in boxes) / len(boxes)))
    fills = sorted(r["fills"])
    return {"start_i": r["start_i"], "end_i": r["end_i"],
            "start_s": round(r["start_i"] / fps, 2), "end_s": round((r["end_i"] + 1) / fps, 2),
            "seconds": round(n / fps, 2), "samples": n, "box": [r0, r1, c0, c1],
            "band_rows": r1 - r0 + 1, "band_cols": c1 - c0 + 1,
            "fill": round(fills[len(fills) // 2], 3)}


def text_runs(masks, fps=1.0) -> "list[dict]":
    """单块口径的**文字块出现段**（保留给旧调用方/单测）：一帧最多看一块（`text_block_box`）。"""
    frames = []
    for mask in masks:
        box = text_block_box(mask)
        if not box:
            frames.append([])
            continue
        r0, r1, c0, c1 = box
        frames.append([{"box": list(box), "sig": block_signature(mask, box),
                        "fill": float(mask[r0:r1 + 1, c0:c1 + 1].mean())}])
    return text_runs_multi(frames, fps)


def text_scan_shape(width, height) -> "tuple[int, int]":
    """全画面文字块 pass 的采样高（宽固定 `TEXT_WIDTH`）—— 由 L0 显式宽高算出，取偶。"""
    scale_h = max(2, int(round(int(height) * TEXT_WIDTH / max(int(width), 1))))
    return scale_h - scale_h % 2, TEXT_WIDTH


def text_frames_iter(path, width, height, max_frames=TEXT_MAX_FRAMES):
    """⭐ §23.114：**全画面**字幕/花字 pass —— 1 fps · gray · 宽 `TEXT_WIDTH`（按帧**流式**读）。

    ⛔ 尺寸全由 L0 给（高 = 画幅高 × `TEXT_WIDTH`/画幅宽，取偶）—— 绝不靠字节数反推
       （同 `check_curve_bytes` 纪律）。
    ⛔ 为什么必须流式：全画面帧（480×1067 量级 ≈ 512 KB/帧）在 `TEXT_MAX_FRAMES=1800` 下
       整段驻留要 **922 MB**（旧底部带只有 480×320 ⇒ 276 MB）⇒ 这里逐帧 yield，由调用方
       用完即弃（画像只留"每帧最多 `TEXT_MAX_BLOCKS` 个小块"的紧凑结果）。
    返回 `(生成器, scale_h, 采样宽, 每帧字节数)`：生成器逐帧给 `(scale_h, 宽)` uint8 帧。
    """
    np = _numpy()
    scale_h, wid = text_scan_shape(width, height)
    fb = wid * scale_h
    ffmpeg = jianying_ffmpeg()
    proc = subprocess.Popen([ffmpeg, "-v", "error", "-i", str(path),
                             "-vf", f"fps=1,scale={wid}:{scale_h}",
                             "-frames:v", str(max_frames), "-f", "rawvideo",
                             "-pix_fmt", "gray", "pipe:1"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=_NO_WINDOW)
    # ⚠️ 必须**同时**抽干 stderr：本机 ffmpeg 解这支样片时会刷几百行解码告警，
    #    不抽就会把 64 KB 的 stderr 管道写满 ⇒ ffmpeg 阻塞 ⇒ 我们读 stdout 也永远读不到
    #    （实测：全画面 pass 直接**死锁**，`subprocess.run` 那种 communicate() 双读才不会）。
    err_buf = bytearray()

    def _drain_err():
        try:
            while True:
                chunk = proc.stderr.read(4096)
                if not chunk:
                    return
                if len(err_buf) < 4096:
                    err_buf.extend(chunk[:4096 - len(err_buf)])
        except (OSError, ValueError):
            return

    err_thread = threading.Thread(target=_drain_err, daemon=True)
    err_thread.start()
    buf = bytearray()

    def gen():
        try:
            while True:
                while len(buf) < fb:
                    chunk = proc.stdout.read(fb - len(buf))
                    if not chunk:
                        return
                    buf.extend(chunk)
                yield np.frombuffer(bytes(buf[:fb]), dtype=np.uint8).reshape(scale_h, wid)
                del buf[:fb]
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass
            rc = proc.wait()
            err_thread.join(timeout=5)
            try:
                proc.stderr.close()
            except OSError:
                pass
            if rc != 0:
                raise ProbeUnavailable(
                    f"全画面抽帧命令失败 rc={rc}: {bytes(err_buf).decode('utf-8', 'replace')[:200]}")

    return gen(), scale_h, wid, fb


def keyframe_text_regions(paths, times, width, height, max_blocks=TEXT_MAX_BLOCKS) -> "list[dict]":
    """⭐ 2026-11-02（设计 §1 动作 1）：**素材侧**画面文字块 —— 在 V2 已抽好的关键帧上跑，
    判据与样片画像**同一套**（`edge_mask` ＋ `text_blocks_in_frame`，⛔ 一个字都不读）。

    ⛔ **零额外 ffmpeg**（直接读 `probe_keyframes` 抽好的 JPEG）、零新依赖（Pillow ＋ numpy）。
    ⭐ 口径（如实标注）：关键帧 ≤4 张 ⇒ 只答"这几个时刻**有没有**像字的块、在哪一带、填充多少"，
    ⛔ **不代表整条素材的时间覆盖** ✗ —— 帧与帧之间有没有字**不知道**（⛔ 不许外推 ✗）。
    返回 `[{"at": t, "count": n, "blocks": [{"pos","center_frac","col_frac","fill"}…]}, …]`
    —— 只留紧凑结论（⛔ 不留掩码、不留框像素 ✓）。个别帧读图失败 ⇒ 跳过那一帧（⛔ 不拖垮素材）。
    """
    from PIL import Image                                        # noqa: PLC0415
    np = _numpy()
    scale_h, scale_w = text_scan_shape(width, height)
    out = []
    for p, t in zip(paths or [], times or []):
        try:
            with Image.open(str(p)) as im:
                gray = np.asarray(im.convert("L").resize((scale_w, scale_h)), dtype=np.uint8)
            mask = edge_mask(gray)
            blocks = []
            for blk in text_blocks_in_frame(mask, max_blocks=max_blocks):
                r0, r1, c0, c1 = blk["box"]
                blocks.append({
                    "pos": text_position_name(r0, r1, scale_h),
                    "center_frac": round((r0 + r1 + 1) / 2.0 / scale_h, 3),
                    "col_frac": round((c0 + c1 + 1) / 2.0 / scale_w, 3),
                    "fill": round(float(blk.get("fill") or 0), 3),
                })
            out.append({"at": round(float(t), 2), "count": len(blocks), "blocks": blocks})
        except Exception:                                         # noqa: BLE001
            continue                                              # 单帧失败只跳过（如实缺席，⛔ 不猜）
    return out


def edge_mask(frame, threshold=TEXT_EDGE_T):
    """单帧"笔画边缘"二值掩码（|gx|+|gy| ≥ 阈值）—— 纯 numpy，无 cv2。"""
    np = _numpy()
    f = frame.astype(np.float32)
    gx = np.zeros_like(f)
    gy = np.zeros_like(f)
    gx[:, 1:-1] = f[:, 2:] - f[:, :-2]
    gy[1:-1, :] = f[2:, :] - f[:-2, :]
    return (np.abs(gx) + np.abs(gy)) >= float(threshold)


def edge_masks(band_frames, threshold=TEXT_EDGE_T) -> "list":
    """逐帧掩码（保留给旧调用方/单测）：判据只有一份，见 `edge_mask()`。"""
    return [edge_mask(band_frames[i], threshold) for i in range(int(band_frames.shape[0]))]


def _pct(values, q):
    """线性插值分位数（纯 Python：⛔ 不依赖 numpy —— 精简版要在任何环境下都算得出来）。"""
    xs = sorted(float(v) for v in (values or []))
    if not xs:
        return None
    if len(xs) == 1:
        return round(xs[0], 3)
    pos = (len(xs) - 1) * float(q)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return round(xs[lo], 3)
    return round(xs[lo] + (xs[hi] - xs[lo]) * (pos - lo), 3)


def sample_shot_list(cuts, dur_s) -> "list[float]":
    """段落时长**明细** = 相邻切点之间的间隔（含首尾）。

    ⛔ 与 `shot_stats()` 是**同一个口径**（边界 `[0] + cuts + [dur]`、丢弃 ≤0.01s 的空段），
       只是把明细留了下来 —— 第 2 轮的同款尺度按「样片自己的段落分位区间」取，
       所以必须先有明细。⚠️ 体积护栏 `SAMPLE_SHOTS_MAX`：超长样片只留前 2000 段（如实标注）。
    """
    bounds = [0.0] + sorted(float(c) for c in (cuts or [])) + [float(dur_s or 0.0)]
    shots = [round(b - a, 2) for a, b in zip(bounds, bounds[1:]) if b - a > 0.01]
    return shots[:SAMPLE_SHOTS_MAX]


def text_frames_from_raw(raw_path, wid, scale_h, fb):
    """⭐ §23.208：三合一解码里文字流那一路的**流式**逐帧读（⛔ 不整段驻留内存）。

    ⛔ 与 `text_frames_iter` 同纪律：尺寸全由 `text_scan_shape` 给，**不靠字节数反推**；
       尾帧字节对不上 ⇒ `ProbeUnavailable`（⛔ 绝不静默算出半帧垃圾）。
    """
    np = _numpy()
    with open(raw_path, "rb") as fh:
        while True:
            chunk = fh.read(fb)
            if not chunk:
                return
            if len(chunk) < fb:
                raise ProbeUnavailable(f"全画面抽帧尾帧字节不符（{len(chunk)} B / 应为 {fb} B）")
            yield np.frombuffer(chunk, dtype=np.uint8).reshape(scale_h, wid)


def _framecrc_times(text: bytes) -> "list[float] | None":
    """解析 framecrc 输出的**实测帧时刻表**：头行 `#tb 0: n/d` 给时间基，数据行第 3 字段是 pts。

    ⛔ 任何异常（缺时间基 / 行解析不出 / pts 不严格递增——同步层补帧就是重复 pts）
       ⇒ 返回 None ⇒ 调用方整段回退 uniform，⛔ 不许带错表硬跑。
    """
    tb = None
    pts = []
    for raw in (text or b"").decode("ascii", "replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            if line.startswith("#tb 0: "):
                num, _, den = line[len("#tb 0: "):].partition("/")
                try:
                    tb = float(num) / float(den)
                except (ValueError, ZeroDivisionError):
                    return None
            continue
        fields = line.split(",")
        if len(fields) < 3:
            continue
        try:
            pts.append(int(fields[2]))
        except ValueError:
            return None
    if tb is None or tb <= 0.0 or not pts:
        return None
    if any(b <= a for a, b in zip(pts, pts[1:])):
        return None
    return [round(p * tb, 4) for p in pts]


def sample_video_passes(path, dur_s, fps, w, h, select_expr=None) -> dict:
    """⭐ §23.208：密采样 + 粗曲线 + 文字块**三路解码合一**（一个 ffmpeg 进程，split 分支）。

    产出 3 个**临时文件**（tempfile.mkdtemp；`tmp` 键返回目录路径，调用方**用后整目录删**）：
      · dense：`fps={fps},scale=160:90`（自适应时再加 `select={select_expr}`）→ rgb24；
        ⛔ 带 select 时输出加 `-fps_mode passthrough`（select 丢帧留下的 pts 空洞会被
        同步层按输出帧率用重复帧填满 —— 实测 known.mp4 101 真帧 → 129 字节帧）。
      · curve：`fps=1/{step},scale+pad`（与 `probe_curve` 同滤镜）+ `trim`（帧数同旧 `-frames:v 180`）
      · text：`fps=1,scale={wid}x{scale_h}`（与 `text_frames_iter` 同滤镜）+ `trim`（同旧 1800 帧）
        ⛔ 体积门：预估 > `TEXT_MERGE_MAX_BYTES` ⇒ 这一路**不进合并**（返回 None，走流式单趟）

    ⛔ 纪律（单条能力失败不弄垮整张画像）：
      · 进程整体失败 ⇒ 三路全 None（调用方走旧单趟）；
      · 单路字节不符 ⇒ 只废那一路；自适应时 dense 的**帧数校验在调用方**（解码后按实际
        帧数反推帧时刻表比对，对不上 ⇒ 整段回退 uniform，⛔ 不许带错表硬跑）。
      · 成本记账：三路同进程 ⇒ 总耗时记在 `ms`（调用方写进 `port.ms.merge`），
        `dense_ms` 同值（密采样是主路），curve/text 记 0（成本已并进主路，⛔ 不重复相加）。
    """
    out = {"dense": None, "curve": None, "text": None, "ms": 0,
           "dense_ms": 0, "curve_ms": 0, "text_ms": 0, "dense_times": None,
           "tmp": "", "note": ""}
    tmp = tempfile.mkdtemp(prefix="aj_merge_")
    out["tmp"] = tmp
    try:
        ffmpeg = jianying_ffmpeg()
    except ProbeUnavailable as exc:
        out["note"] = f"三合一解码不可用（{_brief(exc)}）"
        return out
    step_c = curve_step(float(dur_s or 0.0), CURVE_MIN_STEP_S)
    rate = f"1/{step_c:.3f}" if step_c >= 1.0 else f"{1.0 / step_c:.3f}"
    scale_h, wid = text_scan_shape(w, h)
    fb_text = wid * scale_h
    text_est = min(float(dur_s or 0.0) + 1.0, float(TEXT_MAX_FRAMES)) * fb_text
    want_text = text_est <= TEXT_MERGE_MAX_BYTES
    n_branch = 3 if want_text else 2
    # ⛔ filter_complex 里同一标签重复定义会悄悄接错链（实测教训）⇒ 分支标签固定 b0/b1/b2
    parts = [f"[0:v]split={n_branch}[b0][b1]" + ("[b2]" if want_text else "")]
    parts.append(f"[b0]fps={float(fps):.3f},scale={SAMPLE_W}:{SAMPLE_H}"
                 + (f",select={select_expr}" if select_expr else "") + "[da]")
    if select_expr:
        # ⭐ §23.208：保留帧的 pts 用 framecrc 支路**实测**成帧时刻表（⛔ 不构造反推：
        #   rawvideo 不带时间戳，而 fps 网格帧数受源 pts 细节影响，预算是错的）。
        #   ⛔ metadata=mode=print 在这台剪映 ffmpeg 是空转（实测）⇒ 只能用 framecrc。
        parts.append("[da]split[da1][da2]")
    parts.append(f"[b1]fps={rate},scale={CURVE_W}:{CURVE_H}:force_original_aspect_ratio=decrease,"
                 f"pad={CURVE_W}:{CURVE_H}:(ow-iw)/2:(oh-ih)/2,"
                 f"trim=duration={CURVE_MAX_FRAMES * step_c - 0.001:.6f}[ca]")
    fd = os.path.join(tmp, "dense.raw")
    fc = os.path.join(tmp, "curve.raw")
    ft = ""
    if want_text:
        parts.append(f"[b2]fps=1,scale={wid}:{scale_h},"
                     f"trim=duration={TEXT_MAX_FRAMES - 0.001:.3f}[ta]")
        ft = os.path.join(tmp, "text.raw")
    cmd = [ffmpeg, "-v", "error", "-i", str(path), "-filter_complex", ";".join(parts)]
    if select_expr:
        # ⛔ select 丢帧留下 pts 空洞 ⇒ 同步层按输出帧率用重复帧填满（实测 known.mp4：
        #    101 真帧 → 129 字节帧）⇒ passthrough 关掉补帧，字节数才等于保留帧数。
        cmd += ["-fps_mode", "passthrough", "-map", "[da1]", "-f", "rawvideo",
                "-pix_fmt", "rgb24", fd,
                "-fps_mode", "passthrough", "-map", "[da2]", "-f", "framecrc", "-"]
    else:
        cmd += ["-map", "[da]", "-f", "rawvideo", "-pix_fmt", "rgb24", fd]
    cmd += ["-map", "[ca]", "-f", "rawvideo", "-pix_fmt", "rgb24", fc]
    if want_text:
        cmd += ["-map", "[ta]", "-f", "rawvideo", "-pix_fmt", "gray", ft]
    started = time.time()
    try:
        crc_out = _run(cmd)
    except ProbeUnavailable as exc:
        out["note"] = f"三合一解码进程失败（{_brief(exc)}）⇒ 三路都退回单趟"
        return out
    out["ms"] = int((time.time() - started) * 1000)
    out["dense_ms"] = out["ms"]                       # 主路成本 = 整个进程
    fb_dense = SAMPLE_W * SAMPLE_H * 3
    try:
        data = Path(fd).read_bytes()
    except OSError as exc:
        data = b""
        out["note"] += f"密采样临时文件读不出（{_brief(exc)}）⇒ 退回单趟；"
    if data:
        if _sample_bad_bytes("三合一密采样", len(data), fb_dense, SAMPLE_W, SAMPLE_H):
            out["note"] += "密采样字节不符 ⇒ 退回单趟；"
        else:
            out["dense"] = data
    if select_expr and out["dense"] is not None:
        out["dense_times"] = _framecrc_times(crc_out)
        if not out["dense_times"]:
            out["note"] += "framecrc 帧时刻表解析不出 ⇒ 调用方回退 uniform；"
    try:
        data = Path(fc).read_bytes()
        curve_from_bytes(data, step_c, 0)              # ⛔ 先过尺寸守卫才敢交付
        out["curve"] = {"raw": data, "step_s": step_c}
    except OSError as exc:
        out["note"] += f"曲线临时文件读不出（{_brief(exc)}）⇒ 退回单趟；"
    except ProbeUnavailable as exc:
        out["note"] += f"曲线字节不符（{_brief(exc)}）⇒ 退回单趟；"
    if want_text:
        try:
            size = Path(ft).stat().st_size
        except OSError as exc:
            size = 0
            out["note"] += f"文字流临时文件读不出（{_brief(exc)}）⇒ 退回流式单趟；"
        if size <= 0 or size % fb_text:
            out["note"] += (f"文字流字节不符（{size} B / 每帧 {fb_text} B）"
                            f"⇒ 退回流式单趟；")
        else:
            out["text"] = {"file": ft, "scale_h": scale_h, "wid": wid,
                           "fb": fb_text, "frames": size // fb_text}
    return out


def sample_portrait(path, dur_cap_note=True, adaptive=True) -> dict:
    """对**一个 MP4 成片**做手法画像（只读：⛔ 不写任何帧、不碰用户素材目录、不联网）。

    ⛔ 单条能力失败**只记 note**、不让整张画像失败（与 `probe()` 的素材级隔离同纪律）。
    """
    np = _numpy()
    port = {"path": str(path), "name": Path(str(path)).name, "notes": [], "ms": {}}
    t_all = time.time()
    try:
        port["file_bytes"] = int(Path(str(path)).stat().st_size)
    except OSError:
        pass
    meta = probe_meta(path)
    dur_s = float(meta.get("duration_s") or 0.0)
    port["meta"] = {"duration_s": dur_s, "width": meta.get("width"), "height": meta.get("height"),
                    "duration_us": meta.get("duration"), "kind": meta.get("kind")}
    w, h = int(meta.get("width") or 0), int(meta.get("height") or 0)
    if meta.get("kind") != "video" or not w or not h:
        port["notes"].append("这不是一条可分析的视频（图片/音频/尺寸未知）⇒ 画像不可得")
        port["not_available"] = list(SAMPLE_NOT_AVAILABLE)
        port["ms"]["total"] = int((time.time() - t_all) * 1000)
        return port

    # ── ⓪ 音轨预跑（⭐ §23.208：自适应抽帧要先知道 onset 才谈得上"节奏点前后细看"）──
    beats = None
    beats_ms = None
    try:
        _b0 = time.time()
        beats = probe_beats(path, with_envelope=True)
        beats_ms = int((time.time() - _b0) * 1000)
    except ProbeUnavailable as exc:
        port["notes"].append(f"音轨预跑跳过（{_brief(exc)}）⇒ 细看区回退 uniform")

    # ── ① 密采样 pass（⭐ §23.208：三合一解码 + 音频引导自适应细看）──────────────────
    fps = sample_analysis_fps(dur_s)
    onsets0 = (beats or {}).get("onsets") or []
    zones = adaptive_dense_zones(dur_s, onsets0) if (fps >= SAMPLE_FPS_LADDER[0] and adaptive) else None
    expr = adaptive_dense_expr(zones) if zones else None
    port["sampling"] = {
        "dense": {"fps": fps, "size": f"{SAMPLE_W}x{SAMPLE_H}", "pix_fmt": "rgb24",
                  "frame_bytes": SAMPLE_W * SAMPLE_H * 3, "scale_mode": "拉伸（⛔ 不 pad：pad 会自己加黑边）",
                  "max_frames": SAMPLE_MAX_FRAMES, "fps_ladder": list(SAMPLE_FPS_LADDER),
                  "mode": ("adaptive" if zones else "uniform")},
        "coarse_curve": {"fps": CURVE_MIN_STEP_S, "size": f"{CURVE_W}x{CURVE_H}",
                         "why": "复用已验收的 V1 公开口径（高光/切点对照）"},
        "text_scan": {"fps": 1, "width": TEXT_WIDTH, "scope": "全画面",
                      "why": ("全画面扫字幕/花字（§23.114：用户实测「非底部也有很多字幕」"
                              "⇒ ⛔ 不再只抽底部安全区）；按帧流式读，⛔ 不整段驻留内存"),
                      "max_blocks_per_frame": TEXT_MAX_BLOCKS},
        "audio": {"rate": BEAT_RATE, "frame": BEAT_FRAME, "max_seconds": BEAT_MAX_SECONDS,
                  "why": "复用 probe_beats 的同一份 RMS 包络"},
    }
    if zones:
        port["sampling"]["dense"].update({
            "fine_zones": zones, "fine_step_s": ADAPT_FINE_STEP_S,
            "floor_step_s": ADAPT_FLOOR_STEP_S, "head_s": ADAPT_HEAD_S,
            "onset_half_s": ADAPT_ONSET_HALF_S,
            "why": ("用户方案 2：片头 4s + 每个音频 onset ±0.5s 细看（10fps），其余隔帧粗看"
                    "（5fps 地板）；onset 只覆盖音轨可解码段 ⇒ 超出部分自然落进粗看区"),
        })
    luma = diff = None
    content = None
    tone_basis = None
    merged = None
    try:
        merged = sample_video_passes(path, dur_s, fps, w, h, select_expr=expr)
    except ProbeUnavailable as exc:      # 理论上不抛（内部全兜住），保险
        port["notes"].append(f"三合一解码不可用（{_brief(exc)}）⇒ 各 pass 退回旧单趟")
        merged = None
    if merged and merged.get("ms"):
        port["ms"]["merge"] = merged["ms"]
        port["sampling"]["merged_passes"] = {
            "one_process": True,
            "parts": [k for k in ("dense", "curve", "text") if merged.get(k) is not None],
            "note": merged["note"] or ("三路同进程 ⇒ 成本记在 dense（主路）与 merge 键；"
                                       "单路失败 ⇒ 那一路退回旧单趟"),
        }
    try:
        md = merged.get("dense") if merged else None
        dense_times = None
        fallback_why = None
        if md is not None and zones:
            fb_dense = SAMPLE_W * SAMPLE_H * 3
            dense_times = merged.get("dense_times")
            if not dense_times or len(dense_times) != len(md) // fb_dense:
                # ⛔ 实测帧时刻表与密采样帧数分了叉 ⇒ 整段回退 uniform（不许带错表硬跑）
                fallback_why = (f"framecrc 实测时刻表 {len(dense_times) if dense_times else 0} 帧 "
                                f"≠ 密采样 {len(md) // fb_dense} 帧 ⇒ 整段回退 uniform")
                dense_times = None
                md = None
        if md is not None:
            luma, rgb_sub, tone_basis, nframes = dense_from_bytes(md, SAMPLE_W, SAMPLE_H, fps)
            step = 1.0 / fps
            dense_ms = merged["dense_ms"]
        else:
            if zones and fallback_why is None:
                fallback_why = "三合一解码没跑出密采样 ⇒ 自适应一并回退 uniform（单趟 uniform 解码）"
            if fallback_why:
                # 画像必须**如实改口**：mode 翻回 uniform、细看区键撤掉、fallback 留痕。
                expr = None
                port["sampling"]["dense"]["mode"] = "uniform"
                for _k in ("fine_zones", "fine_step_s", "floor_step_s", "head_s",
                           "onset_half_s", "why"):
                    port["sampling"]["dense"].pop(_k, None)
                port["sampling"]["dense"]["fallback"] = fallback_why
            luma, rgb_sub, tone_basis, step, dense_ms, nframes = dense_luma(path, fps)
        diff = frame_diffs(luma)
        content = frame_means(luma) > SAMPLE_CONTENT_LUMA
        port["ms"]["dense"] = dense_ms
        port["sampling"]["dense"].update({"frames": nframes, "bytes": nframes * SAMPLE_W * SAMPLE_H * 3,
                                          "step_s": round(step, 4),
                                          "frames_with_content": int(content.sum())})
    except ProbeUnavailable as exc:
        port["notes"].append(f"密采样跳过（{_brief(exc)}）")
        step = 1.0 / fps

    # ── ② 切点与转场（复用 `_cuts`；转场是**近似**五分类 + 硬切 30fps 复核）──────────────
    events = []
    refine = {"fps": REFINE_FPS, "windows": 0, "reclassified": 0, "confirmed": 0,
              "inconclusive": 0, "note": "密采样没跑 ⇒ 复核也没跑"}
    if luma is not None and diff is not None and diff.size >= 2:
        events = transition_events(luma, diff, step, times=dense_times)
        # ⭐ §23.207：10fps 密采样会把 0.1~0.2s 短转场误判成硬切（用户真机缺陷 2026-11-03：
        #    「我里面用了多种转场，为什么会被认定为硬切」）⇒ 每个硬切抽 30fps 小窗复核。
        # ⭐ §23.208：`step_tol` = 密采样最大步长（自适应粗看区 0.2s ⇒ 复核容差随它放宽；
        #    uniform 时 None ⇒ 与旧口径一模一样）。
        max_step = max(b - a for a, b in zip(dense_times, dense_times[1:])) if dense_times else None
        _r0 = time.time()
        try:
            events, refine = _refine_hard_cuts(events, path, dur_s, step_tol=max_step)
        except Exception as exc:                                # noqa: BLE001 —— 复核绝不许弄垮整张画像
            refine = {"fps": REFINE_FPS, "windows": 0, "reclassified": 0, "confirmed": 0,
                      "inconclusive": 0, "note": f"复核异常被隔离（{_brief(exc)}）⇒ 保留原判"}
        port["ms"]["refine"] = int((time.time() - _r0) * 1000)
    classes = {}
    for e in events:
        classes[e["cls"]] = classes.get(e["cls"], 0) + 1
    real = [e for e in events if e["cls"] != "无明显过渡"]
    cuts = [e["t_s"] for e in real]
    port["transitions"] = {
        "events": events,
        "count": len(events),
        "classes": classes,
        "share": {k: round(v / len(events), 3) for k, v in classes.items()} if events else {},
        "note": SAMPLE_CLASS_NOTE,
        "refine": refine,
        "basis": (f"切点判据 = 既有 `_cuts()`（绝对门槛 {CUT_MIN_ABS:.0f} + 邻域下四分位×{CUT_LOCAL_FACTOR} + "
                  f"局部极大，常量一个字未改）；渐变判据 = 连续帧差 ∈[{GRADUAL_FLOOR}, {CUT_MIN_ABS}) "
                  f"且两侧安静（见 `gradual_runs`）；「硬切」再经 30fps 小窗按形状复核（见 `refine`，"
                  f"§23.207：10fps 会把 0.1~0.2s 短转场误判成硬切）"
                  + (f"；采样步长混合（细看 {ADAPT_FINE_STEP_S}s / 粗看 {ADAPT_FLOOR_STEP_S}s）⇒ "
                     f"切点/跨度时刻按构造帧时刻表映射，邻域窗口按**秒**量（§23.208）"
                     if dense_times else "")),
    }
    port["cuts"] = {"count": len(cuts), "times_s": [round(c, 2) for c in cuts],
                    "note": "这里只算**真的换镜**的那些（「无明显过渡」不计入切点）"}

    # ── ③ 粗曲线（复用已验收 V1）：高光窗口 / 运动曲线 / 亮度曲线 / 对照切点 ─────────
    curve = None
    try:
        mc = merged.get("curve") if merged else None
        if mc is not None:
            curve = curve_from_bytes(mc["raw"], mc["step_s"], merged["ms"])
            port["ms"]["coarse_curve"] = 0      # 成本已并进三合一进程（ms.merge / ms.dense）
        else:
            started = time.time()
            curve = probe_curve(path, meta.get("duration"))
            port["ms"]["coarse_curve"] = int((time.time() - started) * 1000)
        visual = visual_from_curve(curve)
        port["motion"] = {
            "step_s": visual["step_s"],
            "motion_curve": visual["motion_curve"],
            "luma_curve": visual["luma_curve"],
            "highlights": visual["highlights"],
            "coarse_cuts_s": visual["cuts_s"],
            "note": "运动/亮度曲线与高光窗口 = **复用已验收的 V1 公开口径**（⛔ 没另立第二套）",
        }
        port["coarse_cuts_s"] = visual["cuts_s"]
        # ⭐ §23.114 异常②的口径说明（**量出来的**，⛔ 不改任何常量）：粗口径是
        #    "保留宽高比 + pad"⇒ 竖屏素材内容只占 25% 面积 ⇒ 帧差被摊薄 ≈4 倍 ⇒ `_cuts()`
        #    的绝对门槛 25 过不去。用户真样片实测：粗口径 1 秒量化 cuts_s=[] 而密采样 5 刀。
        dil = coarse_dilution(w, h)
        port["motion"]["coarse_vs_dense"] = {
            "coarse": dil, "coarse_cuts_s": visual["cuts_s"],
            "dense_cuts_s": [round(c, 2) for c in cuts],
            "coarse_max_motion": round(float(curve["motion"].max()), 2) if curve["motion"].size else None,
            "dense_max_diff": round(float(diff.max()), 2) if diff is not None and diff.size else None,
            "cut_threshold": CUT_MIN_ABS,
            "note": ("粗口径（1 fps · 保留宽高比 + pad）与密采样（拉伸、不 pad）是**两套不同口径**："
                     "粗口径给「每秒运动量」的正规口径（喂 `aj-facts.json` 与节奏判据，⛔ 一个字未改），"
                     "密采样只服务这张画像。pad 会让竖屏素材的内容只占 "
                     f"{dil['area_frac'] * 100:.0f}% 面积 ⇒ 帧差被摊薄约 {dil['dilution']} 倍 ⇒ "
                     f"真切点的粗口径帧差低于绝对门槛 {CUT_MIN_ABS} ⇒ 粗口径 cuts_s 可能为空"
                     "（⚠️ 这不是「没切」，画像以**密采样**的切点为准）"),
        }
        port["motion"].update(fast_slow_windows(curve["motion"], float(curve["step_s"])))
        # ⭐ 慢段的**去伪**：黑场/空段在曲线上也是"运动≈0"，但它不是慢镜
        #    ⇒ 逐段算"有内容帧的比例"，不足一半的如实标成「黑场/空段（不是慢镜）」。
        detail = []
        for seg in (port["motion"].get("slow_windows") or []):
            if content is None:
                detail.append({"span_s": seg, "label": "（内容比例未知）"})
                continue
            if dense_times is None:
                a, b = int(seg[0] / step), min(int(seg[1] / step), int(content.size))
            else:    # ⭐ §23.208：变步长 ⇒ 按帧时刻表找下标（⛔ int(秒/步长) 会错位）
                a = int(np.searchsorted(dense_times, seg[0]))
                b = min(int(np.searchsorted(dense_times, seg[1], side="right")),
                        int(content.size))
            ratio = float(content[a:b].mean()) if b > a else 0.0
            detail.append({"span_s": seg, "content_ratio": round(ratio, 2),
                           "label": ("慢镜候选（画面有内容且很静）" if ratio >= 0.5
                                     else "黑场/空段（不是慢镜）")})
        port["motion"]["slow_windows_detail"] = detail
    except ProbeUnavailable as exc:
        port["notes"].append(f"粗曲线跳过（{_brief(exc)}）")
        port["motion"] = {"note": f"曲线不可得（{_brief(exc)}）"}
        port["coarse_cuts_s"] = []
    if diff is not None and diff.size >= 3:
        port["motion"]["speed_change"] = speed_change_hints(diff, step, content, times=dense_times)

    # ── ④ 节奏与结构（全部由切点推出；高光/记忆点复用已验收口径）─────────────────
    port["rhythm"] = {
        "cuts_per_second": round(len(cuts) / dur_s, 3) if dur_s > 0 else None,
        "shots": shot_stats(cuts, dur_s),
        # ⭐ §23.116：段落**明细**也留下（口径与 `shot_stats()` 逐字相同，只是不再只给聚合）。
        #    为什么必须有它：第 2 轮要按「样片自己的段落分位区间」当成同款要求的尺度
        #    （⛔ 不新拍审美阈值 ⇒ 尺度从样片自己推）。纯附加字段，⛔ 一个既有字段都不动。
        "shots_s": sample_shot_list(cuts, dur_s),
        "busiest": busiest_window(cuts, dur_s),
        "basis": "段落 = 相邻切点之间的间隔（含首尾）；平均刀速 = 切点数 / 时长",
    }

    # ── ⑤ 调性（亮度/对比/色偏/饱和 ⇒ 家族）────────────────────────────────────
    tone = {"basis_note": "只统计**有内容**的帧（近黑帧不算，⛔ 否则黑头黑尾素材会被自己的黑帧带偏）",
            "sample_basis": tone_basis}
    if luma is not None and rgb_sub is not None and rgb_sub.shape[0] >= 3:
        sub_luma = frame_luma(rgb_sub)
        fm = sub_luma.reshape(sub_luma.shape[0], -1)
        keep = fm.mean(axis=1) > SAMPLE_CONTENT_LUMA
        if int(keep.sum()) >= 5:
            f = rgb_sub[keep].astype(np.float32)
            lm = fm[keep]
            mx, mn = f.max(axis=3), f.min(axis=3)
            sat = float((((mx - mn) / np.maximum(mx, 1.0)).mean()) * 100)
            rgb = f.reshape(-1, 3).mean(axis=0)
            rb = float(rgb[0] / max(float(rgb[2]), 1e-6))
            tone.update({
                "brightness": round(float(lm.mean()), 1),
                "contrast": round(float(lm.std(axis=1).mean()), 1),
                "saturation": round(sat, 1),
                "rb_ratio": round(rb, 3),
                "color_rgb": [round(float(v), 1) for v in rgb],
                "frames_used": int(keep.sum()), "frames_seen": int(fm.shape[0]),
                "index": tone_family(round(float(lm.mean()), 1), round(float(lm.std(axis=1).mean()), 1),
                                     round(sat, 1), round(rb, 3)),
            })
        else:
            tone["note"] = (f"有内容的采样帧只有 {int(keep.sum())} 帧（<5）⇒ 调性不可得"
                            f"（这支样片大部分是黑场/纯色）")
    else:
        tone["note"] = "调性不可得（密采样没抽到帧）"
    port["tone"] = tone

    # ── ⑥ 画幅 / 黑边 / 竖屏 ───────────────────────────────────────────────────
    orient = "方" if abs(w - h) <= max(2, 0.02 * max(w, h)) else ("竖屏" if h > w else "横屏")
    ratio = (w / h) if h else 0.0
    common = {"16:9": 16 / 9, "9:16": 9 / 16, "4:3": 4 / 3, "3:4": 3 / 4, "1:1": 1.0,
              "2.39:1": 2.39, "2.35:1": 2.35, "21:9": 21 / 9}
    label = next((k for k, v in common.items() if abs(ratio - v) <= 0.02 * v), None)
    frame_info = {"width": w, "height": h, "orientation": orient,
                  "aspect": round(ratio, 4),
                  "aspect_label": label or f"其它（{w}:{h}）",
                  "note": "画幅来自 L0（素材自身的宽高），黑边只在**有内容**的帧上量"}
    if luma is not None:
        frame_info.update(bars_from_luma(luma))
    port["frame"] = frame_info

    # ── ⑦ 字幕 / 花字（**全画面**有没有文字块 / 出现几次 / 每次多长 / **在哪一带**）──────
    scale_h, scale_w = text_scan_shape(w, h)
    exclude = bar_band_exclusion(frame_info, scale_h, scale_w)
    text = {"scope": "全画面（⛔ 不再只扫底部安全区）",
            "resolution_s": 1.0,
            "sample_px": [scale_w, scale_h], "frame_px": [w, h],
            "max_blocks_per_frame": TEXT_MAX_BLOCKS,
            "height_window_frac": [TEXT_MIN_HEIGHT_FRAC, TEXT_MAX_HEIGHT_FRAC],
            "position_rule": "按块行中心分带：< 1/3 上 · 1/3~2/3 中 · ≥ 2/3 下",
            "bar_exclusion": exclude,
            "note": ("⛔ 只判「有没有一块像字的像素块」，**文字内容一个字都不读**（本轮不做 OCR）；"
                     "⚠️ 时间分辨率 = 1 秒（fps=1 采样）⇒ 起止时刻有 ±1 秒的颗粒度")}
    try:
        started = time.time()
        mt = merged.get("text") if merged else None
        if mt is not None:
            # ⭐ §23.208：文字流跟着三合一进程一起解出来了 ⇒ 流式读临时文件（⛔ 不整段驻留）
            gen = text_frames_from_raw(mt["file"], mt["wid"], mt["scale_h"], mt["fb"])
            scan_h, scan_w, fb = mt["scale_h"], mt["wid"], mt["fb"]
            base_ms = merged["ms"]        # ffmpeg 成本已并进三合一进程
        else:
            gen, scan_h, scan_w, fb = text_frames_iter(path, w, h)
            base_ms = 0
        sums = np.zeros((scan_h, scan_w), dtype=np.float64)
        sumsqs = np.zeros_like(sums)
        n_content = 0
        per_frame = []
        for frame in gen:
            mask = edge_mask(frame)
            if exclude:
                # ⛔ 黑边带内一律不算文字块（用同一张画像里已测到的黑边结论）
                for a, b in exclude["rows"]:
                    mask[a:b + 1, :] = False
                for a, b in exclude["cols"]:
                    mask[:, a:b + 1] = False
            blocks = text_blocks_in_frame(mask)
            per_frame.append([{"box": blk["box"], "sig": block_signature(mask, blk["box"]),
                               "fill": blk["fill"]} for blk in blocks])
            if float(frame.mean()) > SAMPLE_CONTENT_LUMA:
                f = frame.astype(np.float64)
                sums += f
                sumsqs += f * f
                n_content += 1
        port["ms"]["text_scan"] = base_ms + int((time.time() - started) * 1000)
        singles = []
        runs = text_runs_multi(per_frame, fps=1.0, sub_threshold=singles)
        bands = {"上": 0, "中": 0, "下": 0}
        for r in runs:
            r0, r1, c0, c1 = r["box"]
            r["frame_row_frac"] = [round(r0 / scan_h, 3), round((r1 + 1) / scan_h, 3)]
            r["frame_col_frac"] = [round(c0 / scan_w, 3), round((c1 + 1) / scan_w, 3)]
            r["position"] = text_position_name(r0, r1, scan_h)
            r["center_frac"] = round((r0 + r1 + 1) / 2.0 / scan_h, 3)
            bands[r["position"]] = bands.get(r["position"], 0) + 1
            r.pop("start_i", None)
            r.pop("end_i", None)
        for s in singles:
            r0, r1, c0, c1 = s["box"]
            s["frame_row_frac"] = [round(r0 / scan_h, 3), round((r1 + 1) / scan_h, 3)]
            s["frame_col_frac"] = [round(c0 / scan_w, 3), round((c1 + 1) / scan_w, 3)]
            s["position"] = text_position_name(r0, r1, scan_h)
            s["center_frac"] = round((r0 + r1 + 1) / 2.0 / scan_h, 3)
            s["why"] = (f"只出现 1 个 1 秒采样（`TEXT_MIN_RUN_SAMPLES={TEXT_MIN_RUN_SAMPLES}` 要求"
                        f"连续 {TEXT_MIN_RUN_SAMPLES} 个）⇒ 按既有口径**不算「出现一次」**，"
                        f"⛔ 但也不静默丢掉：最常见的原因是**字幕逐秒换字** ⇒ 相邻秒的块签名 "
                        f"IoU 掉到 `TEXT_STABLE_IOU={TEXT_STABLE_IOU}` 以下（实测 0.17~0.21）")
            s.pop("start_i", None)
            s.pop("end_i", None)
        text.update({"blocks": runs, "count": len(runs), "bands": bands,
                     "seconds_each": [r["seconds"] for r in runs],
                     "samples_seen": len(per_frame), "samples_with_content": n_content,
                     "blocks_per_frame_max": max([len(x) for x in per_frame] or [0])})
        if singles:
            text["sub_threshold_blocks"] = sorted(singles, key=lambda s: s["start_s"])
            text["sub_threshold_count"] = len(singles)
            text["sub_threshold_note"] = (
                f"另有 {len(singles)} 个「孤点」文字块：只出现 1 个 1 秒采样 ⇒ 按既有口径"
                f"（`TEXT_MIN_RUN_SAMPLES={TEXT_MIN_RUN_SAMPLES}`）**不算「出现一次」**，"
                f"⛔ 但如实列出（多数是**字幕逐秒换字**导致签名 IoU 不到 "
                f"`TEXT_STABLE_IOU={TEXT_STABLE_IOU}` ⇒ 同一行字幕被打散）")
        # ── ⭐ §23.115 每条块的**类型倾向**（⛔ 只是倾向、可解释；⛔ 不做 OCR ⇒ 一个字都没读）────
        # ⛔ 纯加法：只读上面已经算好的字段，**一个字都不回写**进 `text_runs_multi()` 的判据
        #    ⇒ 「有没有块 / 出现几次 / 多长」的判定与阈值一字未改（`text["count"]` 等字段照旧）。
        _longs = [r for r in runs if int(r.get("samples") or 0) >= TEXT_LEAN_STABLE_SAMPLES]
        for _b in list(runs) + list(singles):
            _b["type_lean"] = text_type_lean(_b, single=_b in singles, long_boxes=_longs)
            _truth = text_human_truth_hits(_b)
            if _truth:
                _b["human_confirmed"] = _truth[0]["note"]
        text["type_lean"] = text_lean_overview(list(runs) + list(singles))
        stats = static_ring_stats(sums, sumsqs, n_content)
        hint = screen_record_verdict(stats)
        if hint:
            text["screen_record_hint"] = hint
        elif stats:
            text["static_ring"] = stats       # ⛔ 判不出就不写"疑似录屏"，但如实留测量值
    except ProbeUnavailable as exc:
        text["note"] = f"全画面文字块扫描不可得（{_brief(exc)}）"
        port["notes"].append(f"全画面文字块扫描跳过（{_brief(exc)}）")
    port["text"] = text
    # ⭐ §23.208：三合一解码的临时文件**用后即删**（文字流是流式读的 ⇒ 必须等 ⑦ 读完再删）
    if merged and merged.get("tmp"):
        try:
            shutil.rmtree(merged["tmp"], ignore_errors=True)
        except OSError:
            pass

    # ── ⑧ 音轨：静音段 / 响度包络 / 有没有伴奏垫底 / onset（复用 probe_beats）─────
    audio = {"note": "⛔ BGM 的**曲目名**不可得（只能测节奏与响度）"}
    started = time.time()
    try:
        if beats is None:    # ⭐ §23.208：⓪ 已预跑过 ⇒ 直接复用（⛔ 不再重复解码音轨）
            beats = probe_beats(path, with_envelope=True)
        audio["ms"] = beats_ms if beats_ms is not None else int((time.time() - started) * 1000)
        port["ms"]["beats"] = audio["ms"]
        if beats.get("note"):
            audio["note"] = beats["note"]
            audio["has_audio"] = False
        else:
            audio["has_audio"] = True
            audio.update({k: beats.get(k) for k in
                          ("onsets", "climax_s", "climax_ratio", "climax_sustain", "climax_window",
                           "rms", "threshold", "seconds", "silence_segments", "loudness_dbfs")})
            audio["onset_count"] = len(beats.get("onsets") or [])
            segs = beats.get("silence_segments") or []
            silent_s = sum(b - a for a, b in segs)
            audio["silence_seconds"] = round(silent_s, 2)
            audio["silence_ratio"] = round(silent_s / dur_s, 3) if dur_s else None
            rms = beats.get("rms")
            if rms is not None and float(rms) < SILENT_RMS:
                audio["bed_hint"] = "近乎全程静音（复用探针的 RMS 口径）⇒ 谈不上伴奏垫底"
            else:
                loud = [v for v in (beats.get("loudness_dbfs") or []) if v > -40.0]
                frac = (len(loud) / len(beats.get("loudness_dbfs") or [1])) if beats.get("loudness_dbfs") else 0.0
                onsets = beats.get("onsets") or []
                gaps = [b - a for a, b in zip(onsets, onsets[1:])]
                disp = None
                if len(gaps) >= 3:
                    mean = sum(gaps) / len(gaps)
                    disp = (float(np.std(np.array(gaps))) / mean) if mean > 0 else None
                regular = disp is not None and disp <= aj_checks.MATERIAL_BEAT_REGULAR
                audio["onset_gap_dispersion"] = round(disp, 3) if disp is not None else None
                audio["loud_fraction"] = round(frac, 3)
                audio["bed_hint"] = (
                    ("疑似**持续伴奏垫底**" if frac >= 0.7 else "声音只管一段（疑似只在前/中段）")
                    + (f"；拍点间隔相对离散 {disp:.3f} ≤ {aj_checks.MATERIAL_BEAT_REGULAR} ⇒ 节奏规整（像是配乐/卡点）"
                       if regular else
                       ("；拍点间隔离散度测不出（onset 太少）" if disp is None
                        else f"；拍点间隔离散 {disp:.3f} > {aj_checks.MATERIAL_BEAT_REGULAR} ⇒ 节奏不规整（更像口播/音效）")))
            cov = float(beats.get("seconds") or 0)
            if cov < dur_s - 0.5:
                audio["coverage_s"] = beats.get("seconds")
                if dur_s > BEAT_MAX_SECONDS:
                    audio["coverage_note"] = (
                        f"音轨类字段只覆盖前 {cov}s（样片 {round(dur_s, 1)}s 超过 "
                        f"`BEAT_MAX_SECONDS={BEAT_MAX_SECONDS}` 的既有上限 ⇒ 之后没解）")
                    audio["coverage_reason"] = "既有上限（样片长于上限）"
                else:
                    # ⭐ §23.114 异常①：口径对不上（用户真样片：音轨 25.774s / 画面 29.434s，
                    #    而 BEAT_MAX_SECONDS=120 根本没触发）⇒ **先复核，再如实写口径**。
                    audio["coverage_reason"] = "音轨解码可达长度短于画面"
                    try:
                        re_check = audio_decode_recheck(path, cov)
                        audio["coverage_recheck"] = re_check
                        if re_check.get("same_as_capped"):
                            audio["coverage_note"] = (
                                f"音轨类字段只覆盖前 {cov}s，而画面 {round(dur_s, 3)}s"
                                f"（差 {round(dur_s - cov, 3)}s）。⛔ **不是** "
                                f"`BEAT_MAX_SECONDS={BEAT_MAX_SECONDS}` 的上限（{round(dur_s, 1)}s "
                                f"没到上限）：**不带 `-t` 上限**重解出的 PCM 长度完全相同"
                                f"（{re_check.get('no_cap_seconds')}s）⇒ 差在**这支文件音轨自身的"
                                f"可解码长度**（本机 ffmpeg 在 {cov}s 之后对该音轨连续报错并放弃，"
                                f"AAC 报 `Invalid data found`；实测与复现见档案 §23.114）"
                                f"⇒ 如实记为「只覆盖前 {cov}s」，⛔ 不据此推断「片子后面没声音」")
                        else:
                            audio["coverage_note"] = (
                                f"⚠️ 音轨类字段只覆盖前 {cov}s，但**不带 `-t` 上限**重解能拿到 "
                                f"{re_check.get('no_cap_seconds')}s ⇒ 这是**抓取上限/复用逻辑**"
                                f"的问题（不是音轨短）。⛔ 未擅自改既有 `probe_beats` 行为"
                                f"（它同时喂 `aj-facts.json` 与节拍判据）⇒ 如实标注原值与差额")
                    except ProbeUnavailable as exc:
                        audio["coverage_note"] = (
                            f"音轨类字段只覆盖前 {cov}s（画面 {round(dur_s, 3)}s）；"
                            f"复核不可得（{_brief(exc)}）⇒ ⛔ 不猜原因")
    except ProbeUnavailable as exc:
        audio.update({"has_audio": False, "note": f"音轨不可得（{_brief(exc)}）"})
    finally:
        # ⛔ 无论成功失败都记耗时（画像里"音轨 Nonems"这种残缺行本身就是不可读的）
        port["ms"]["beats"] = audio.get("ms") or int((time.time() - started) * 1000)
    port["audio"] = audio

    # ── ⑨ 切点-节拍对齐率（⭐ 本轮的重点之一）───────────────────────────────────
    onsets = (port.get("audio") or {}).get("onsets") or []
    align = beat_alignment(cuts, onsets, spans=[e.get("span_s") for e in real])
    if port["audio"].get("coverage_s"):
        align["coverage_note"] = f"onset 只覆盖前 {port['audio']['coverage_s']}s ⇒ 之后的切点不参与比对"
    port["beat_alignment"] = align

    port["not_available"] = list(SAMPLE_NOT_AVAILABLE)
    port["ms"]["total"] = int((time.time() - t_all) * 1000)
    if dur_cap_note and dur_s > BEAT_MAX_SECONDS and not port["audio"].get("coverage_note"):
        port["notes"].append(f"样片时长 {dur_s:.1f}s 超过音轨分析上限 {BEAT_MAX_SECONDS}s ⇒ "
                             f"onset/静音/响度只覆盖前 {BEAT_MAX_SECONDS}s")
    return port


def _sample_human(port: dict) -> str:
    """画像的**人读版**（说人话）。⛔ 只用 GBK 也有的字符（无 ✓/⛔/emoji ⇒ 真机控制台不炸）。"""
    m = port.get("meta") or {}
    fr = port.get("frame") or {}
    tr = port.get("transitions") or {}
    al = port.get("beat_alignment") or {}
    rh = port.get("rhythm") or {}
    tone = port.get("tone") or {}
    aux = port.get("motion") or {}
    txt = port.get("text") or {}
    aud = port.get("audio") or {}
    ln = []
    ln.append(f"[样片画像] {port.get('name')}")
    ln.append(f"  文件    {port.get('path')}（{port.get('file_bytes', '?')} B）")
    ln.append(f"  画幅    {m.get('width')}x{m.get('height')} · {fr.get('orientation')} · "
              f"{fr.get('aspect_label')}")
    if fr.get("bars"):
        ln.append(f"  黑边    有条状黑边：" + "、".join(
            f"{k}（平均 luma {v['mean_luma']}，{v['frames_dark'] * 100:.0f}% 的内容帧是黑的）"
            for k, v in fr["bars"].items()))
    else:
        ln.append(f"  黑边    {fr.get('note')}（内容帧内的平均 luma {fr.get('inner_mean_luma')}）")
    ln.append(f"  时长    {m.get('duration_s')}s · 有内容的帧 {fr.get('content_ratio')}"
              f"（{fr.get('content_frames')}/{fr.get('frames')}）")
    ln.append("")
    # 一句话
    cls_txt = "、".join(f"{k} {v}" for k, v in (tr.get("classes") or {}).items()) or "无"
    rate = al.get("rate")
    align_txt = ("对齐率不可得（" + str(al.get("note")) + "）" if rate is None
                 else f"切点-节拍对齐率 {rate * 100:.0f}%（容差 ±{al.get('tolerance_ms')}ms，"
                      f"中位偏差 {al.get('median_dev_ms')}ms）")
    ln.append("一句话")
    ln.append(f"  这是一支 {m.get('duration_s')}s 的{fr.get('orientation')}{fr.get('aspect_label')}成片："
              f"共 {port.get('cuts', {}).get('count')} 刀（{cls_txt}），"
              f"平均 {rh.get('cuts_per_second')} 刀/秒，镜头中位 {((rh.get('shots') or {}).get('median_s'))}s；"
              f"调性偏「{tone.get('index', {}).get('main', '未知')}」；{align_txt}。")
    ln.append("")
    # 采样口径
    s = port.get("sampling") or {}
    d = s.get("dense") or {}
    ln.append("采样口径（这一张画像就是这些帧算出来的）")
    ln.append(f"  密采样  fps={d.get('fps')} · {d.get('size')} · {d.get('pix_fmt')} · "
              f"每帧 {d.get('frame_bytes')} B（已知，不靠反推）· {d.get('scale_mode')} · "
              f"实际 {d.get('frames')} 帧 / step={d.get('step_s')}s（阶梯上限 {d.get('max_frames')} 帧："
              f"长样片自动降帧率 {d.get('fps_ladder')}）")
    ln.append(f"  粗曲线  fps={s.get('coarse_curve', {}).get('fps')} · {s.get('coarse_curve', {}).get('size')}"
              f"（复用已验收的 V1 口径，高光/切点对照用）")
    ln.append(f"  全画面文字块  fps=1 · {s.get('text_scan', {}).get('why')} · "
              f"宽 {s.get('text_scan', {}).get('width')}（每帧最多报 "
              f"{s.get('text_scan', {}).get('max_blocks_per_frame')} 块）")
    ln.append(f"  音轨    PCM {s.get('audio', {}).get('rate')}Hz 单声道 · 帧 {s.get('audio', {}).get('frame')} · "
              f"上限 {s.get('audio', {}).get('max_seconds')}s（复用 probe_beats 的同一份 RMS 包络）")
    ms = port.get("ms") or {}
    ln.append(f"  耗时    密采样 {ms.get('dense')}ms · 粗曲线 {ms.get('coarse_curve')}ms · "
              f"全画面文字块 {ms.get('text_scan')}ms · 音轨 {ms.get('beats')}ms · 合计 {ms.get('total')}ms")
    ln.append("")
    # 切点
    ln.append(f"切点与转场（{tr.get('count')} 个变化点 / 其中真换镜 {port.get('cuts', {}).get('count')} 刀）")
    for e in (tr.get("events") or []):
        ln.append(f"  {e['t_s']:>7.2f}s  {e['cls']}  「{e['why']}」"
                  f"  峰值帧差 {e['peak_diff']} / 前后差 {e['persist']} / 跨度 {e['span_frames']} 帧")
    if not tr.get("events"):
        ln.append("  （没测到任何变化点）")
    ln.append(f"  对照   既有 V1 口径的 cuts_s = {port.get('coarse_cuts_s')}（1 秒量化；"
              f"密采样把它精化到 {port.get('cuts', {}).get('times_s')}）")
    cv = aux.get("coarse_vs_dense")
    if cv and not cv.get("coarse_cuts_s") and cv.get("dense_cuts_s"):
        ln.append(f"    ⚠️ 粗口径为空而密采样有 {len(cv['dense_cuts_s'])} 刀 ⇒ 已查明是**口径差异**"
                  f"（不是漏检）：{cv['coarse'].get('why')}；粗口径最大帧差 "
                  f"{cv.get('coarse_max_motion')} < 绝对门槛 {cv.get('cut_threshold')}，"
                  f"密采样最大帧差 {cv.get('dense_max_diff')} ⇒ 切点以密采样为准")
        ln.append(f"    {cv.get('note')}")
    ln.append(f"  ⚠️ {tr.get('note')}")
    ln.append(f"  判据    {tr.get('basis')}")
    ln.append("")
    # 节拍
    ln.append("切点-节拍对齐（用**样片自己的音轨**）")
    if aud.get("has_audio"):
        ln.append(f"  onset {aud.get('onset_count')} 个（前 {aud.get('seconds')}s）· 参考容差 ±{al.get('tolerance_ms')}ms · "
                  f"对齐 {al.get('aligned')}/{al.get('count')} · "
                  f"对齐率 {('不可得' if al.get('rate') is None else str(round(al['rate'] * 100)) + '%')} · "
                  f"中位偏差 {al.get('median_dev_ms')}ms · 最大 {al.get('max_dev_ms')}ms")
        for p in (al.get("pairs") or [])[:8]:
            span = ("" if p["span_s"][1] - p["span_s"][0] < 0.25
                    else f"（跨 {p['span_s'][0]}~{p['span_s'][1]}s，onset 落进区间就算 0）")
            ln.append(f"    刀 {p['cut_s']:>6.2f}s{span} ↔ 最近 onset {p['nearest_onset_s']:>6.3f}s "
                      f"（偏差 {p['dev_ms']:+d}ms）")
        if al.get("note"):
            ln.append(f"    {al['note']}")
    else:
        note = str(al.get("note") or "")
        if note.startswith("这支样片"):
            ln.append(f"  音轨里没测到 onset ⇒ {note}")
        else:
            ln.append("  音轨不可得（原因见上一段「音轨」）⇒ 对齐率如实写「不可得」，⛔ 不写 0%")
    ln.append("")
    # 节奏结构
    sh = rh.get("shots") or {}
    ln.append("节奏与结构")
    ln.append(f"  平均刀速 {rh.get('cuts_per_second')} 刀/秒 · 段落 {sh.get('count')} 段："
              f"最短 {sh.get('min_s')}s / 中位 {sh.get('median_s')}s / 最长 {sh.get('max_s')}s")
    if rh.get("busiest"):
        b = rh["busiest"]
        ln.append(f"  最密的一段（快剪记忆点）{b['start_s']}~{b['end_s']}s 里 {b['cuts']} 刀"
                  f"（滑动 {b['window_s']}s 窗口）")
    if aux.get("highlights"):
        ln.append("  运动型高光（复用 V1 口径）：" +
                  "、".join(f"{x['start']}~{x['end']}s（峰值运动 {x['peak']}）" for x in aux["highlights"]))
    else:
        ln.append("  运动型高光：无（这支样片没有「运动明显更强」的段落 —— 字段缺席 = 事实）")
    ln.append(f"  快段依据 {aux.get('fast_basis')}")
    ln.append(f"  慢段依据 {aux.get('slow_basis')}")
    if aux.get("slow_windows_detail"):
        for d in aux["slow_windows_detail"]:
            ln.append(f"    {d['span_s'][0]}~{d['span_s'][1]}s ⇒ {d.get('label')}"
                      f"（有内容帧比例 {d.get('content_ratio')}）")
    elif aux.get("slow_count") == 0:
        ln.append("    实测：全片没有 ≥1s 的「近乎静止」段")
    if aud.get("climax_s") is not None:
        ln.append(f"  音轨高潮 {aud.get('climax_s')}s（峰值/90 分位 = {aud.get('climax_ratio')}，"
                  f"可用窗口 {aud.get('climax_window')}）")
    if aux.get("speed_change"):
        sp = aux["speed_change"]
        ln.append("  速度变化（近似，只给候选、不给倍率）")
        if sp.get("basis"):
            ln.append(f"    依据 {sp['basis']}；基准中位 {sp.get('median_diff')}（{sp.get('median_basis')}）")
        ln.append(f"    疑似慢放/近静止 {sp.get('slow_count')} 处"
                  + (f"：{sp.get('slow_windows')}" if sp.get("slow_windows") else "")
                  + f"；疑似快放/急促 {sp.get('fast_count')} 处"
                  + (f"：{sp.get('fast_windows')}" if sp.get("fast_windows") else ""))
        if not sp.get("basis"):
            ln.append(f"    {sp.get('note')}")
    ln.append("")
    # 调性
    ln.append("调性（亮度/对比/色偏/饱和 ⇒ 家族）")
    if tone.get("index"):
        idx = tone["index"]
        ln.append(f"  主族「{idx.get('main')}」· 全部描述词 {'、'.join(idx.get('words') or []) or '无'}")
        ln.append(f"  实测    亮度 {tone.get('brightness')} · 对比 {tone.get('contrast')} · "
                  f"饱和 {tone.get('saturation')} · R/B {tone.get('rb_ratio')} · RGB {tone.get('color_rgb')}"
                  f"（用了 {tone.get('frames_used')} 帧有内容的帧 / 抽样源 {tone.get('sample_basis')}）")
        ln.append(f"  分档依据 {idx.get('basis')}")
        ln.append(f"  选族起点 {idx.get('closest_jianying_family') or '（无）'} —— {idx.get('closest_note')}")
    else:
        ln.append(f"  不可得：{tone.get('note')}")
    ln.append(f"  {tone.get('basis_note')}")
    ln.append("")
    # 字幕
    ln.append("字幕/花字（**全画面**扫描，⛔ 不读内容）")
    if txt.get("count"):
        ln.append(f"  测到 {txt['count']} 次文字块（{txt.get('scope')}；"
                  f"{txt.get('samples_seen')} 个 1 秒采样；"
                  f"位置分布 上 {txt.get('bands', {}).get('上')} / 中 {txt.get('bands', {}).get('中')} / "
                  f"下 {txt.get('bands', {}).get('下')}）")
        for b in txt.get("blocks") or []:
            ln.append(f"    {b['start_s']}~{b['end_s']}s（约 {b['seconds']}s）· 位置 {b['position']}"
                      f"（中心 {b.get('center_frac')}）· 占画面 行 {b['frame_row_frac']} / "
                      f"列 {b['frame_col_frac']} · 块内笔画占比 {b.get('fill')}")
            ln.append(f"      类型 {(b.get('type_lean') or {}).get('lean')}"
                      f"（{text_lean_inline(b.get('type_lean'))}）")
            if b.get("human_confirmed"):
                ln.append(f"      人工确认 {b['human_confirmed']}")
        ln.append(f"  分带规则 {txt.get('position_rule')}")
    if txt.get("sub_threshold_count"):
        ln.append(f"  孤点    {txt.get('sub_threshold_note')}")
        for b in txt.get("sub_threshold_blocks") or []:
            ln.append(f"    {b['start_s']}~{b['end_s']}s · 位置 {b['position']}"
                      f"（中心 {b.get('center_frac')}）· 占画面 行 {b['frame_row_frac']} / "
                      f"列 {b['frame_col_frac']} · 块内笔画占比 {b.get('fill')}")
            ln.append(f"      类型 {(b.get('type_lean') or {}).get('lean')}"
                      f"（{text_lean_inline(b.get('type_lean'))}）")
            if (b.get("type_lean") or {}).get("same_place_elsewhere"):
                ln.append(f"      {(b['type_lean'])['same_place_elsewhere']}")
            if b.get("human_confirmed"):
                ln.append(f"      人工确认 {b['human_confirmed']}")
    else:
        ln.append(f"  **全画面都没测到**稳定的文字块（{txt.get('samples_seen')} 个 1 秒采样）")
    # ⭐ §23.115：**总体类型倾向**（贴纸/花字 vs 字幕）—— ⛔ 只给倾向 + 依据，⛔ 不是判定
    tl = txt.get("type_lean")
    if tl:
        ln.append("  类型倾向（注意 只是**倾向**，⛔ 不是判定：本轮不做 OCR ⇒ 一个字都没读）")
        ln.append(f"    总体    {tl.get('summary')}")
        for p in tl.get("sticker_places") or []:
            if int(p.get("blocks") or 0) > 1:
                ln.append(f"    贴纸那处 行 {p['row_frac']} / 列 {p['col_frac']} —— "
                          f"{p['blocks']} 段（各 {p['seconds_each']}s，跨 {p['span_s'][0]}~{p['span_s'][1]}s）"
                          f"⇒ 位置重合 ⇒ 很可能是**同一件固定物**（⛔ 说不出是同一件还是几件：不做 OCR）")
            else:
                ln.append(f"    贴纸那处 行 {p['row_frac']} / 列 {p['col_frac']} —— 只有 1 段"
                          f"（{p['seconds_each'][0]}s，{p['span_s'][0]}~{p['span_s'][1]}s）"
                          f"⇒ 这一段自己就是一处（⛔ 是贴纸还是花字：不做 OCR ⇒ 说不出）")
        ln.append(f"    判据    {tl.get('rule')}")
        for t in tl.get("human_truth") or []:
            ln.append(f"    人工确认 行 {t['row_frac']} / 列 {t['col_frac']} = **{t['what']}**"
                      f"（命中 {t['matched_blocks']} 段）—— {t['note']}")
        ln.append(f"    {tl.get('who_confirmed')}")
        ln.append(f"    {tl.get('not_a_verdict')}")
    ex = txt.get("bar_exclusion")
    if ex:
        ln.append(f"  黑边排除 已测到的黑边（{'、'.join(ex['edges'])}）⇒ 这些条带整体不参与文字块检测："
                  + "；".join(f"行 {a}" for a in ex.get("row_frac") or [])
                  + ("；" if ex.get("row_frac") and ex.get("col_frac") else "")
                  + "；".join(f"列 {a}" for a in ex.get("col_frac") or []))
        ln.append(f"    依据 {ex.get('why')}")
    else:
        ln.append("  黑边排除 没测到条状黑边 ⇒ 无需排除（全画面都参与检测）")
    hint = txt.get("screen_record_hint")
    if hint:
        ln.append(f"  ⚠️ {hint['advice']}")
        ln.append(f"    依据 {hint['why']}")
        ln.append(f"    {hint['not_a_verdict']}")
    else:
        st = txt.get("static_ring") or {}
        ln.append(f"  疑似录屏 ⛔ 判不出（不写结论）：外圈固定率 {st.get('ring_fixed')} / "
                  f"内部 {st.get('inner_fixed')} / 固定的外圈里非黑占比 {st.get('ring_fixed_lit')}"
                  f" ⇒ 三条判据（{TEXT_UI_RING_FIXED} / ×{TEXT_UI_RING_RATIO} / "
                  f"{TEXT_UI_RING_LIT}）没同时成立 ⇒ 如实留测量值，⛔ 不猜")
    ln.append(f"  {txt.get('note')}")
    ln.append("")
    # 音轨
    ln.append("音轨（响度/静音/有没有伴奏垫底）")
    if aud.get("has_audio"):
        ln.append(f"  RMS {aud.get('rms')} · 静音段 {len(aud.get('silence_segments') or [])} 处 / "
                  f"{aud.get('silence_seconds')}s（占 {aud.get('silence_ratio')}）")
        ln.append(f"  响度包络（dBFS，2 秒一桶；复用 curve 量化口径；-120 = 数字静音的夹值）："
                  f"{aud.get('loudness_dbfs')}")
        ln.append(f"  伴奏垫底判断：{aud.get('bed_hint')}")
        if aud.get("coverage_note"):
            ln.append(f"  ⚠️ {aud['coverage_note']}")
    else:
        ln.append(f"  不可得（{aud.get('note')}）")
    ln.append("")
    # 不可得
    ln.append("明确不可得（⛔ 不许假装知道）")
    for item in port.get("not_available") or []:
        ln.append(f"  - {item}")
    if port.get("notes"):
        ln.append("")
        ln.append("本次运行备注")
        for n in port["notes"]:
            ln.append(f"  - {n}")
    return _sample_plain("\n".join(ln)) + "\n"


# ── ⭐ §23.116 想法 2 第 2 轮：画像**进事实**（精简版）+ **同款要求**（每条可检查）────────────
#   两条纪律：
#     ① 精简版进 `aj-facts.json` 的**新键** `sample` ⇒ 执行器注入成脚本全局
#        `AJ_SAMPLE` / `AJ_FACTS["sample"]`（**通道 B，零 token**；与 AJ_FACTS/AJ_BEATS 同一条路）；
#     ② 同款要求**逐条带数值 + 依据**（⛔ 不许是空话），而且判偏离的**尺度全部从样片自己推出来**
#        （样片自己的段落分位 / 事件粒度 / 成片自身段落宽 / 词面重合）
#        ⇒ ⛔ 本轮**没有新拍任何审美阈值**（这是"判据不许放宽"在新增面上的对称要求）。
SAMPLE_COMPACT_KIND = ("样片手法画像·精简版（⛔ 只给量/倾向，⛔ 不给任何名字；"
                       "不可得项逐条见 not_available）")


def _transition_combo_fields(events) -> dict:
    """⭐ §23.205：事件时间线 → 转场**组合项**四个量（纯函数，回归 S10 直接钉它）。

    为什么必须独立成函数：只有"占比"会把「一种转场贯穿全文、没有开场转场」判成同款合规
    （2026-11-03 用户真机缺陷）。全部从既有事件时间线（`events`，按 t_s 排好）推，
    ⛔ 一个判据/阈值都不新拍：
      · 种类 = 真转场（⛔ 硬切不是转场）的去重类别（最多 3 种可分辨）
      · 第一刀/最后一刀 = 第一次/最后一次**真换镜**的类别（转场名不可得 ⇒ 只给类别）
      · 连发 = 相邻两次真换镜**时间窗间隔** < `CLUSTER_GAP_S` 的对数（硬切≈点、转场有跨度）
    """
    real_evs = sorted([e for e in (events or [])
                       if isinstance(e, dict) and str(e.get("cls")) != "无明显过渡"],
                      key=lambda e: float(e.get("t_s") or 0.0))
    effect_kinds = []
    for e in real_evs:
        if str(e.get("cls")) != "硬切" and e.get("cls") not in effect_kinds:
            effect_kinds.append(e.get("cls"))
    opening_cls = real_evs[0].get("cls") if real_evs else None
    ending_cls = real_evs[-1].get("cls") if real_evs else None
    burst_pairs = 0
    for a, b in zip(real_evs, real_evs[1:]):
        a_span = a.get("span_s") or [a.get("t_s"), a.get("t_s")]
        b_span = b.get("span_s") or [b.get("t_s"), b.get("t_s")]
        try:
            if float(b_span[0]) - float(a_span[-1]) < CLUSTER_GAP_S:
                burst_pairs += 1
        except (TypeError, ValueError, IndexError):
            continue
    return {"effect_kinds": effect_kinds, "effect_kind_count": len(effect_kinds),
            "opening_is_transition": (None if opening_cls is None
                                      else bool(opening_cls != "硬切")),
            "ending_is_transition": (None if ending_cls is None
                                     else bool(ending_cls != "硬切")),
            "opening_cls": opening_cls, "ending_cls": ending_cls,
            "burst_pairs": burst_pairs}


def _compact_refine(rf) -> "dict | None":
    """`transitions.refine` 的精简版（reclassified/confirmed/inconclusive 三个计数）。

    ⛔ 只搬 `_refine_hard_cuts` 已经算好的数，⛔ 不重算、不碰阈值；跳过/失败时它自己带 `note`。
    """
    if not isinstance(rf, dict):
        return None
    out = {"fps": rf.get("fps"), "windows": rf.get("windows"),
           "reclassified": rf.get("reclassified"), "confirmed": rf.get("confirmed"),
           "inconclusive": rf.get("inconclusive")}
    if rf.get("note"):
        out["note"] = str(rf["note"])
    return out


def _compact_fresh(compact) -> bool:
    """精简画像是否带**本版字段**（next51：`transitions.refine`）。

    ⭐ 为什么必须有：事实/跨会话缓存里的旧画像没有 `refine` ⇒ 命中后**整个生命周期都补不上**
    （画像说「见 transitions.refine」，事实里却没这个键）。⇒ 缺字段就当**过期**、按老路重算一次。
    ⛔ 这不是新阈值，只是形状门；`refine` 在跳过/失败时也是 dict（带 `note`）⇒ 形状可判。
    """
    tr = (compact or {}).get("transitions") if isinstance(compact, dict) else None
    return isinstance(tr, dict) and isinstance(tr.get("refine"), dict)


def compact_sample_profile(port: dict) -> dict:
    """画像 → **精简版**（纯函数，可单测）。

    ⛔ 纯加法：只读 `sample_portrait()` 已经算好的字段，⛔ 一个判据/阈值都不动。
    ⛔ 不可得项**逐条带上**（`not_available` 原文照抄）—— 事实里也要能读到"不知道什么"。
    """
    m = port.get("meta") or {}
    fr = port.get("frame") or {}
    tr = port.get("transitions") or {}
    rh = port.get("rhythm") or {}
    sh = rh.get("shots") or {}
    mo = port.get("motion") or {}
    to = port.get("tone") or {}
    au = port.get("audio") or {}
    al = port.get("beat_alignment") or {}
    tx = port.get("text") or {}
    tl = tx.get("type_lean") or {}
    dur = float(m.get("duration_s") or 0.0)
    shots = [float(x) for x in (rh.get("shots_s") or [])]
    avg = sh.get("mean_s")
    busiest = rh.get("busiest") or {}
    b_center = None
    if busiest and dur > 0:
        b_center = round(((float(busiest["start_s"]) + float(busiest["end_s"])) / 2.0) / dur, 3)
    climax_s = au.get("climax_s")
    climax_frac = round(float(climax_s) / dur, 3) if (climax_s is not None and dur > 0) else None
    share = tr.get("share") or {}
    cls = tr.get("classes") or {}
    # ⭐ 两类分母必须分清（⚠️ 第一版把「无明显过渡」也算进"非硬切" ⇒ 那是**错的**：
    #    「无明显过渡」= 帧差尖峰但前后画面没真的换镜（更像运动/噪点）⇒ 它**不是一种转场**。
    #    画像原口径 `share` 的分母是**变化点总数**（含「无明显过渡」，⛔ 不动它、照抄）；
    #    而「同款转场风格」要跟**成片**（剪映草稿只看得见"有没有挂转场素材"）比 ⇒
    #    必须用**切点口径**：硬切 + 真转场（闪白/闪黑/渐变叠化）= 真换镜的那些切点。
    real_tr = sum(int(cls.get(k) or 0) for k in ("闪白", "闪黑", "短转场", "渐变叠化"))
    hard_cut = int(cls.get("硬切") or 0)
    cut_like = real_tr + hard_cut
    # ⭐ §23.205：转场是**组合项**（种类/第一刀/最后一刀/连发）⇒ 统一走 `_transition_combo_fields`
    #   （⛔ 内联第二份实现 = 口径必漂；S10 用 inspect 钉这条）
    combo = _transition_combo_fields(tr.get("events") or [])
    fp = None
    try:
        fp = frame_fingerprint(port.get("path") or "")
    except OSError:
        fp = None
    tones = list(to.get("index", {}).get("words") or [])
    # ⭐ 段落明细在**精简版**里有体积护栏（分位是拿**全量**算的，截断只影响明细本身）
    if len(shots) > SAMPLE_COMPACT_SHOT_LIMIT:
        _keep = SAMPLE_COMPACT_SHOT_LIMIT // 2
        shots_out = shots[:_keep] + shots[-(SAMPLE_COMPACT_SHOT_LIMIT - _keep):]
        shots_note = (f"段落明细已截断（共 {len(shots)} 段 ⇒ 只留前 {_keep} 段与后 "
                      f"{SAMPLE_COMPACT_SHOT_LIMIT - _keep} 段）；p10/p50/p90 是拿**全量**算的")
    else:
        shots_out = shots
        shots_note = f"全部 {len(shots)} 段"
    return {
        "kind": SAMPLE_COMPACT_KIND,
        "sample": {"path": port.get("path"), "name": port.get("name"),
                   "duration_s": round(dur, 3), "width": fr.get("width"), "height": fr.get("height"),
                   "orientation": fr.get("orientation"), "aspect_label": fr.get("aspect_label"),
                   "file_bytes": port.get("file_bytes"), "fingerprint": fp},
        "rhythm": {
            "cuts": port.get("cuts", {}).get("count"),
            "cuts_per_second": rh.get("cuts_per_second"),
            "band": aj_checks._pacing_tier_of(float(avg)) if avg else None,
            "avg_shot_s": avg,
            "shot_count": sh.get("count"),
            "shot_min_s": sh.get("min_s"), "shot_p10_s": _pct(shots, 0.10),
            "shot_p50_s": sh.get("median_s"), "shot_p90_s": _pct(shots, 0.90),
            "shot_max_s": sh.get("max_s"),
            "shots_s": shots_out, "shots_s_note": shots_note,
            "band_basis": ("档位与成片**同源**：直接调 `aj_checks._pacing_tier_of()`"
                           "（1.5s / 3.0s 两刀，与 `json_pacing` 内联口径逐字一致）"),
        },
        "transitions": {
            "events": tr.get("count"), "classes": cls, "share": share,
            "hard_cuts": hard_cut, "real_transitions": real_tr,
            "no_transition_events": int(cls.get("无明显过渡") or 0),
            "share_note": ("既有画像口径的占比（分母 = 变化点总数）：" + _fmt_share(share)),
            "hard_cut_share": round(hard_cut / cut_like, 3) if cut_like else None,
            "non_hard_cut_share": round(real_tr / cut_like, 3) if cut_like else None,
            "share_basis": ("`share` 的分母 = **变化点总数**（既有画像口径，含「无明显过渡」，照抄）；"
                            "硬切/非硬切占比的分母 = **切点**（硬切 + 真转场；「无明显过渡」"
                            "不是转场 ⇒ 不计入）—— 成片侧只能从草稿看出「有没有挂转场素材」"
                            "⇒ 必须用切点口径才可比"),
            "note": tr.get("note"),
            # ⭐ next51：精简画像曾整段丢掉 `refine`，而同一个 `note` 却写「见 transitions.refine」⇒
            #   事实里指向一个不存在的键、判据也没法核。只搬已算好的计数，⛔ 不重算。
            "refine": _compact_refine(tr.get("refine")),
            # ⭐ §23.205（组合项）：与"占比"并列的**手法组合**四个量（⛔ 只读上面已算好的数）
            **combo,
            "combo_basis": ("组合项口径：种类 = 真转场（⛔ 硬切不算转场）的去重类别（最多 3 种可分辨）；"
                            "第一刀/最后一刀 = 第一次/最后一次**真换镜**的类别（⛔ 转场名/几刷/布局不可得，"
                            "只给类别）；连发 = 相邻两次真换镜**时间窗间隔** < "
                            f"{CLUSTER_GAP_S}s 的对数（既有常量，⛔ 没新拍阈值）"),
        },
        "beat_alignment": {
            "rate": al.get("rate"), "tolerance_ms": al.get("tolerance_ms"),
            "aligned": al.get("aligned"), "count": al.get("count"),
            "median_dev_ms": al.get("median_dev_ms"), "onset_count": al.get("onset_count"),
            "note": al.get("note") or al.get("coverage_note"),
            "tolerance_basis": ("与成片判据**同一个 150ms**：样片 `aj_probe.ALIGN_TOLERANCE_MS`，"
                                "成片 `aj_checks.BEAT_SYNC_TOLERANCE_US/1000`"),
        },
        "memory_points": {
            "visual_busiest": busiest, "visual_busiest_center_frac": b_center,
            "audio_climax_s": climax_s, "audio_climax_frac": climax_frac,
            "highlights": [[w.get("start"), w.get("end")] for w in (mo.get("highlights") or [])][:4],
            "basis": ("视觉侧 = 切点最密的 3s 窗口（`busiest_window` 既有口径）；"
                      "音频侧 = 音轨高潮（`probe_beats` 的 climax_s）⇒ 两个都只是**位置参考**，"
                      "⛔ 不说样片在那一处到底加了什么（那不可得）"),
        },
        "tone": {
            "main": to.get("index", {}).get("main"), "words": tones,
            "tint": to.get("index", {}).get("tint"), "level": to.get("index", {}).get("level"),
            "brightness": to.get("brightness"), "contrast": to.get("contrast"),
            "saturation": to.get("saturation"), "rb_ratio": to.get("rb_ratio"),
            "basis": to.get("basis_note") or to.get("note"),
        },
        "text_type_lean": {
            "summary": tl.get("summary"), "counts": tl.get("counts"),
            "sticker_places": len(tl.get("sticker_places") or []),
            "blocks": (tx.get("count") or 0) + (tx.get("sub_threshold_count") or 0),
            "not_a_verdict": tl.get("not_a_verdict"),
        },
        "coverage": {"audio_covered_s": au.get("coverage_s"), "note": au.get("coverage_note")},
        "not_available": list(port.get("not_available") or SAMPLE_NOT_AVAILABLE),
        "ms": {"total": (port.get("ms") or {}).get("total")},
    }


def _fmt_share(share: dict) -> str:
    """占比写成「硬切 83% / 闪白 8%」这种**一眼能核**的样子（分母是变化点总数）。"""
    if not share:
        return "（没有变化点）"
    order = ("硬切", "闪白", "闪黑", "渐变叠化", "无明显过渡")
    parts = [f"{k} {round(float(share[k]) * 100):.0f}%" for k in order if k in share]
    return " / ".join(parts) if parts else "（没有变化点）"


def sample_style_requirements(compact: dict) -> "list[str]":
    """精简画像 → **同款要求**（每条都能被检查；纯函数，可单测）。

    ⛔ 每条都必须带：① 样片的实测数值 ② 允许区间/偏离口径 ③ **尺度从哪来**。
    ⛔ 尺度一律取自样片自身（分位 / 事件粒度 / 成片自身段落宽 / 词面重合）→ 本轮**没有新拍阈值**。
    ⛔ 与类型化剪辑规约（`GENRE_PACING`）的关系由 `aj_run.py` 单独打一行如实提示（冲突不静默）。
    """
    if not compact:
        return []
    rh = compact.get("rhythm") or {}
    tr = compact.get("transitions") or {}
    al = compact.get("beat_alignment") or {}
    mp = compact.get("memory_points") or {}
    to = compact.get("tone") or {}
    tl = compact.get("text_type_lean") or {}
    dur = float((compact.get("sample") or {}).get("duration_s") or 0.0)
    out = []
    # ① 节奏
    if rh.get("avg_shot_s"):
        out.append(
            f"① 同款节奏：样片段均 {rh['avg_shot_s']}s（{rh.get('band')} 档；档位口径与成片判据**同源**："
            f"1.5s / 3.0s 两刀），样片自己的段落区间 p10~p90 = {rh.get('shot_p10_s')}~{rh.get('shot_p90_s')}s"
            f" → 只说明偏快：先按内容定镜头，⛔ 不要求每镜 {rh['avg_shot_s']}s")
    # ② 段落结构
    if dur > 0 and rh.get("cuts_per_second") is not None:
        b = mp.get("visual_busiest") or {}
        where = (f"，最密 3s 窗口在 {b.get('start_s')}~{b.get('end_s')}s"
                 if b else "")
        out.append(
            f"② 同款段落结构：样片 {rh.get('shot_count')} 段 / {round(dur, 2)}s = "
            f"{rh.get('cuts_per_second')} 刀每秒{where} → 只说明这是快切结构：先按内容定镜头，"
            f"⛔ 不按“时长×刀速”换算段数、也不拿样片段数当目标")
    # ③ 转场风格占比
    if tr.get("non_hard_cut_share") is not None:
        cut_n = int(tr.get("hard_cuts") or 0) + int(tr.get("real_transitions") or 0)
        pct = round(float(tr["non_hard_cut_share"]) * 100)
        out.append(
            f"③ 同款转场风格：样片 {cut_n} 刀＝硬切 {tr.get('hard_cuts')} 刀"
            f"（{round(float(tr.get('hard_cut_share') or 0) * 100):.0f}%）＋真转场 "
            f"{tr.get('real_transitions')} 刀（{pct}%）→ 只作风格参考：按内容关系选，"
            f"⛔ 不为凑比例/种类硬换"
            f"（另有 {tr.get('no_transition_events')} 处「无明显过渡」**不是转场**，与成片不可比；"
            f"⛔ 具体转场名/闪白闪黑**不可得**）")
    # ④ 切点-节拍对齐率
    if al.get("rate") is not None:
        out.append(
            f"④ 同款卡点：样片切点-节拍对齐率 {round(float(al['rate']) * 100):.0f}%"
            f"（{al.get('aligned')}/{al.get('count')} 刀踩点，容差 ±{al.get('tolerance_ms')}ms —— "
            f"与成片判据是**同一个 150ms**）→ 只作参考：不需要卡点就不追")
    else:
        out.append("④ 同款卡点：⛔ 样片这一项**不可得**（"
                   f"{al.get('note') or '音轨里没测到 onset'}）→ 不据此要求成片卡点")
    # ⑤ 记忆点位置（**只作参照**：位置可以照样片，但记忆点≠必须加特效）
    if mp.get("visual_busiest_center_frac") is not None:
        cl = mp.get("audio_climax_frac")
        out.append(
            f"⑤ 同款记忆点位置（只作参照）：样片最密窗口中心在片长 "
            f"{round(float(mp['visual_busiest_center_frac']) * 100):.0f}%"
            + (f"、音轨高潮在 {round(float(cl) * 100):.0f}%" if cl is not None else "、音轨高潮不可得")
            + f" → 有明确记忆点时，位置落在片长 "
              f"{round(float(mp['visual_busiest_center_frac']) * 100):.0f}% ± 一个成片段落宽"
              f"；记忆点可以是内容事件/结构/节奏强调，⛔ 不要求加特效；"
              f"没有强处理只是不可比，⛔ 别补特效")
    # ⑥ 调性家族 —— ⭐ next49：**描述词不是族名**（next48 只改了 sample 行与 SKILL，
    #    这里仍在教它"声明同一个族" ⇒ 模型若照做，会把「中性自然/冷调」写成冷科技之类 ✗）
    if to.get("main"):
        out.append(
            f"⑥ 同款调性：样片是「{to['main']}」（{'、'.join(to.get('words') or []) or '—'}；"
            f"亮度 {to.get('brightness')} / 对比 {to.get('contrast')} / 饱和 {to.get('saturation')} / "
            f"R-B {to.get('rb_ratio')}）—— 描述词≠族名，⛔ 不要据此写 `TONE_FAMILY`；不写就不检查")
    # ⑦ 文字层类型倾向（⚠️ 只取总体那句话的**前半句**：括号里的口径说明留在事实里，⛔ 别每步重发）
    if tl.get("summary"):
        core = str(tl["summary"]).split("（按")[0].strip()
        out.append(
            f"⑦ 同款文字层：样片「{core}」→ 成片文字层按这个主次给"
            f"（⛔ 只给倾向、未做 OCR；⛔ 一条都没测到就如实说没测到）")
    # ⑨ 字幕节奏（⭐ §23.154 L3）：只有样片**被识别过**才有 —— ⛔ 不猜、⛔ 不拿 0 冒充
    _sp9 = compact.get("speech") or {}
    if _sp9.get("available"):
        out.append(
            f"⑨ 同款字幕节奏：样片 {_sp9.get('cue_count')} 条 / 中位 {_sp9.get('cue_median_s')}s / "
            f"最长 {_sp9.get('cue_max_s')}s（语速 {_sp9.get('cps')} 字/秒）→ 成片每条字幕的**中位时长**"
            f"落在 {_sp9.get('cue_median_s')}s 的 ±50% 内（尺度 = 样片自己的字幕中位，"
            f"⛔ 不是本轮拍的阈值）；直接 `import_srt(srt_path)` 就基本落在这里")
    # ⑩ 转场组合（⭐ §23.205）：转场是**组合项**（种类/第一刀/最后一刀/连发），
    #   ⛔ ③ 只同款"占比"—— 用户真机缺陷（2026-11-03）：「一种转场贯穿全文、没有开场转场」
    #   在占比口径下是"合规"的 ✗。尺度全部取自样片自己的事件时间线，⛔ 没新拍阈值。
    _combo = []
    _kinds = tr.get("effect_kinds") or []
    if len(_kinds) >= 2:
        _combo.append(f"转场**种类** ≥ {len(_kinds)} 种（样片用了「{'、'.join(_kinds)}」"
                      f"→ ⛔ 别一种转场贯穿全文）")
    for _lab, _key, _cls_key in (("第一刀", "opening_is_transition", "opening_cls"),
                                 ("最后一刀", "ending_is_transition", "ending_cls")):
        _want = tr.get(_key)
        if _want is True:
            _combo.append(f"{_lab}挂转场（样片{_lab}是「{tr.get(_cls_key)}」"
                          f"→ 成片{_lab}个接缝也挂转场）")
        elif _want is False:
            _combo.append(f"{_lab}直接切（样片{_lab}是硬切 → 成片{_lab}个接缝⛔ 不挂转场）")
    if tr.get("burst_pairs"):
        _n = int(tr["burst_pairs"])
        _rate = round(_n / dur, 2) if dur > 0 else None
        # ⭐ next51（2026-11-12 真机）：这里原先写「成片同给这个对数」= **绝对处数**，
        #   与 `aj_checks.sample_combo` 的**比例**口径互相矛盾（91.3s 的样片 11 处 ⇒ 20s 片也
        #   被要求 11 处）。改成密度 ⇒ 两侧同源，⛔ 不再照抄处数。
        _combo.append(f"连发 {_n} 处（样片相邻真换镜时间窗间隔 <{CLUSTER_GAP_S}s 的对数"
                      + (f"，样片 {dur:.1f}s ⇒ ≈{_rate} 处/秒 → 成片**按同样密度折算**："
                         f"处数 ≈ {_rate} × 成片秒数，⛔ 不照抄 {_n} 处）" if _rate is not None
                         else "；样片时长缺失 ⇒ 按**同样密度**自己折算，⛔ 不照抄处数）"))
    if _combo:
        out.append("⑩ 同款转场组合：" + "；".join(_combo)
                   + "（转场是**组合项** ⛔ 不是只同款占比；⛔ 具体转场名/几刷/布局/开场动画不可得"
                   "→ 只同款到「种类数/第一刀/最后一刀/连发密度」这一层）")
    # ⑧ 不可得（⛔ 短名单进上下文、**完整原文在事实里**：`AJ_SAMPLE["not_available"]`）
    na = compact.get("not_available") or []
    if na:
        short = "；".join(_brief(x.split("：")[0], 28) for x in na)
        out.append(f"⑧ ⛔ 不可得（不许假装知道；完整原文在 `AJ_SAMPLE[\"not_available\"]`）：{short}"
                   f" → 这一轮只能同款到 ①~⑦、⑩ 那些量")
    return out


def sample_capacity_requirement(compact: dict, request_text: str = "",
                                facts_materials=None) -> str:
    """规划**之前**的承载量提醒（纯函数，可单测；⛔ 不是判据、不拦 rc）。

    为什么要在规划前说：`spec_sample_capacity_note` 只在 spec 写完后才看得到，真机那一轮
    模型已经先按「15s × 1.46 刀/秒 ≈ 22 段」定了 19 段，看到承载力警告时只会想“19 已偏少，
    不能再减”。所以把「点名素材数 × 常规重复上限」提前到同款要求里，让它**先决定段数**。

    口径：每个素材最多 2 次（避免同一场景第三次回来；低于 4 段不提示）；
    样片段均只说明快慢，⛔ 不参与段数换算。
    ⭐ 原话明确允许补充素材（「可以加素材 / 可以补充 / 不限于这些」）⇒ 不再按点名素材数
    给段数上限，改成「先各用 1 次，仍不够就补未用过的不同素材」。
    """
    if not isinstance(compact, dict):
        return ""
    rh = compact.get("rhythm") if isinstance(compact.get("rhythm"), dict) else {}
    try:
        avg = float(rh.get("avg_shot_s") or 0)
    except (TypeError, ValueError):
        return ""
    if not avg or avg > 1.0:
        return ""
    try:
        target = aj_checks.parse_target_seconds(request_text)
    except Exception:                                       # noqa: BLE001
        target = None
    if not target or target < 3:
        return ""
    mats = [m for m in (facts_materials or []) if isinstance(m, dict)]
    sample = compact.get("sample") if isinstance(compact.get("sample"), dict) else {}
    sname = str(sample.get("name") or "")
    spath = str((sample.get("fingerprint") or {}).get("path")
                or sample.get("path") or "")
    spath_key = spath.replace("\\", "/").lower()

    def _is_sample(m):
        name = str((m or {}).get("name") or "")
        path = str((m or {}).get("path") or "").replace("\\", "/").lower()
        return (bool(sname) and name == sname) or (bool(spath_key) and path == spath_key)

    named = [n for n in aj_checks.named_materials(request_text, mats)
             if not (sname and n == sname)]
    if not named:
        return ""
    exts = tuple(str(e).lower() for e in aj_checks.SAMPLE_EXT)
    visual = []
    for m in mats:
        if _is_sample(m):
            continue
        name = str((m or {}).get("name") or "")
        if name not in named or name in visual:
            continue
        kind = str((m or {}).get("kind") or "")
        path = str((m or {}).get("path") or "")
        if kind in ("video", "image") or path.lower().endswith(exts):
            visual.append(name)
    names = visual or named
    n = len(names)
    limit = max(4, n * 2)
    only = aj_checks.named_materials_only(request_text)
    expand = aj_checks.material_expansion_allowed(request_text)
    if expand and not only:
        return (f"承载量：点名 {n} 个画面素材 / 目标 {float(target):g}s（允许补充素材）"
                f" ⇒ 先把这 {n} 个素材各用 1 次；仍不够就从素材夹补充**未用过的干净画面**"
                f"（优先 `text_regions` 为空、`speech` 无内容的素材；带字/口播/测试片只作最后手段；"
                f"同素材最多 2 次；同一主题只取 1 个 —— 视频与图片同主题也算，"
                f"如 stock_work_laptop.mp4 与 stock_photo_work_laptop.jpg）；⛔ 不要为了凑段数重复同一镜头。"
                f"图片可作 1–2 个短镜，但时长必须手工给。"
                f"样片段均 {avg:.2f}s 只说明偏快，不换算段数、不当目标。")
    return (f"承载量：点名 {n} 个画面素材 / 目标 {float(target):g}s"
            + ("（只剪这些）" if only else "")
            + f" ⇒ 常规约 {limit} 段（每素材≤2 次）；样片段均 {avg:.2f}s 只说明偏快，"
            f"⛔ 不换算段数、不当目标；超过 {limit} 段先确认内容，否则合并相邻同素材镜。")


def sample_profile_line(compact: dict) -> str:
    """精简画像的**一行摘要**（打在 `[AJ] sample` 上，⛔ 不把整份画像刷进上下文）。"""
    s = compact.get("sample") or {}
    rh = compact.get("rhythm") or {}
    tr = compact.get("transitions") or {}
    al = compact.get("beat_alignment") or {}
    to = compact.get("tone") or {}
    rate = al.get("rate")
    kinds = tr.get("effect_kind_count")
    bursts = tr.get("burst_pairs")
    open_n = len(compact.get("opening_frames") or [])
    combo = (f"｜转场组合 {kinds}种" + (f"、连发 {bursts}处" if bursts else "")
             if kinds is not None else "")
    return (f"样片 {s.get('name')}（{s.get('duration_s')}s，{s.get('width')}x{s.get('height')}"
            f"{s.get('orientation') or ''}）→ 精简画像已进事实新键 "
            f"`{SAMPLE_COMPACT_FACTS_KEY}`（脚本里 `AJ_SAMPLE` / `AJ_FACTS[\"{SAMPLE_COMPACT_FACTS_KEY}\"]`，"
            f"零 token）｜节奏 {rh.get('band')} 段均 {rh.get('avg_shot_s')}s/{rh.get('cuts')} 刀"
            f"｜非硬切 {round(float(tr.get('non_hard_cut_share') or 0) * 100):.0f}%{combo}"
            f"｜对齐率 {'不可得' if rate is None else str(round(float(rate) * 100)) + '%'}"
            f"｜调性 {to.get('main')}（描述词·非族名）"
            + (f"｜开场帧 {open_n} 张" if open_n else ""))


def opening_frame_names(frames) -> str:
    """开场帧文件名（`open_0000.jpg…open_0011.jpg`）。

    ⛔ `[SAMPLE]` 只给目录时模型会按别的惯例猜 `t0.00.png` ⇒ 被读图门禁拒一次、
    再 glob 一次（2026-11-13 真机）。这里给可照抄的名字。
    ⚠️ 必须压缩：这条与其余画像行同属「一次入口输出 ≤4096 B」的预算（S6 用例卡着），
    12 个全名会多出 ~190 B ⇒ 只印首尾（序号连续时模型能自己补齐）。
    """
    names = [Path(str(f.get("file") or "")).name for f in (frames or [])
             if isinstance(f, dict) and f.get("file")]
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    return f"{names[0]}…{names[-1]}"


def write_sample_into_facts(facts_path, compact: dict) -> "tuple[bool, str]":
    """把精简画像写进事实文件的**新键**（⛔ 别的键一个都不动；没有事实文件就只报一句）。

    ⛔ 三条纪律：
      ① **只写这一个键**：`count` / `materials` / `total_seconds` / `grade` / `local_bgm` … 逐键保留
         （读进来 → 改一个键 → 原子写回 ⇒ 别处的键不会因为这次写入而丢）；
      ② 仍是**同一个事实文件**、原子写回（读 → 改一个键 → 写），⛔ 不写 BOM
         （事实要给模型脚本 `json.load(encoding="utf-8")` 直接读；读回一律 `utf-8-sig` 两兼容）；
      ③ 失败**只报一句**、⛔ 绝不抛异常（画像进不了事实不该把一次剪辑任务拖失败）。
    """
    if not facts_path:
        return False, "没有事实文件路径 ⇒ 画像不落盘（脚本里仍可用 AJ_SAMPLE 由调用方内存注入）"
    try:
        p = Path(facts_path)
        data = {}
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8-sig"))
            except ValueError as exc:
                return False, f"事实文件读不出 JSON（{exc}）⇒ ⛔ 不覆盖它，画像这次不写进事实"
            if not isinstance(data, dict):
                return False, "事实文件顶层不是对象 ⇒ ⛔ 不覆盖它，画像这次不写进事实"
        before = sorted(k for k in data if k != SAMPLE_COMPACT_FACTS_KEY)
        data[SAMPLE_COMPACT_FACTS_KEY] = compact
        atomic_write_text(p, json.dumps(data, ensure_ascii=False, indent=1))
        return True, (f"{p} （{p.stat().st_size} B）新键 `{SAMPLE_COMPACT_FACTS_KEY}` 已写入；"
                      f"既有键逐键保留（{len(before)} 个：{'/'.join(before[:6])}…）")
    except Exception as exc:                                    # noqa: BLE001
        return False, f"写事实失败（{type(exc).__name__}: {exc}）⇒ 画像这次不进事实"


def sample_main(sample_path, json_out="", text_out="", facts_out="", uniform=False) -> int:
    """`--sample` 的入口：跑画像 ⇒ 打印人读版（+ 可选 JSON / 文本落盘）。⛔ 只读，绝不改判据、绝不改 rc 语义。

    ⛔ 与素材感知不同：画像**不写** `aj-frames/`、不写素材清单、不碰用户素材目录
       ⇒ 也就**不需要**探针锁（锁是保护帧目录的）。
    ⭐ §23.116（第 2 轮）：多了 `facts_out`（`--facts`）—— 把**精简画像**写进事实文件的**新键**
       `sample`（⛔ 只加这一个键：`materials`/`count`/`grade`… 逐键保留 ⇒ 素材事实一个字不动）。
       ⛔ 仍然不写 `aj-frames/`、仍然不拿探针锁。
    """
    try:
        port = sample_portrait(sample_path, adaptive=not uniform)
    except ProbeUnavailable as exc:
        print(f"[ERROR] 样片画像不可得：{exc}")
        return 2
    text = _sample_human(port)
    print(text, end="")
    if json_out:
        try:
            atomic_write_text(json_out, json.dumps(port, ensure_ascii=False, indent=1))
            print(f"[SAMPLE-JSON] {json_out} （{Path(json_out).stat().st_size} B）")
        except OSError as exc:
            print(f"[SAMPLE-JSON] 写失败：{exc}")
    if text_out:
        try:
            atomic_write_text(text_out, text)
            print(f"[SAMPLE-TEXT] {text_out} （{Path(text_out).stat().st_size} B）")
        except OSError as exc:
            print(f"[SAMPLE-TEXT] 写失败：{exc}")
    compact = compact_sample_profile(port)
    frames = probe_sample_opening_frames(port.get("path") or sample_path, facts_out)
    if frames:
        compact["opening_frames"] = frames
        _fdir = str(Path(frames[0].get("file") or "").parent) if frames[0].get("file") else ""
        print(f"[SAMPLE] 开场帧 {len(frames)} 张（0–{SAMPLE_OPEN_SECONDS}s）→ read_image：{_fdir} 下 "
              f"{opening_frame_names(frames)}")
    if facts_out:
        ok, msg = write_sample_into_facts(facts_out, compact)
        print(f"[SAMPLE-FACTS] {'OK' if ok else 'SKIP'} {msg}")
    return 0


# ── ⭐ §23.116：`--sample-request "<用户原话>"`（调用方**自己**从原话里取路径）──────────────
#   为什么要有这一支、而不是让模型自己把路径抠出来：与 §5 分级器（`aj_rescan.py --grade`）
#   **完全同一个契约** —— 模型只做一件事：把**用户原话原样**交给调用方；⭐ 判定全在调用方代码里
#   （`aj_checks.parse_sample_path`：只认**盘上真的存在**的视频、多个候选只认**被点名**的那个、
#   分不清就如实说分不清）。⛔ 不然"哪个是样片"就成了模型的一次自由发挥，无法复核也无法回归。
#
#   ⭐ 事实里这个键（`sample`）的寿命：**活到下一次整份重写事实**为止。
#     · 探针的素材支路（`--facts`）与**新会话启动**都是整份重写 ⇒ 旧任务的画像到那时自然消失
#       （这正是要的语义：新任务不该继承上一轮的样片）；
#     · ⚠️ 同一轮任务**中途**素材夹变化走的是 `aj_rescan.py` —— 它 `recompute()` 是
#       `dict(facts)` 起手（见它的 docstring「保留原有未知顶层键」）⇒ **本键逐键保留**，
#       不会在一轮任务中途被静默冲掉（那是本项目最怕的"配了但没生效"形态；回归 S6 直接断言这条）。
def sample_compact_in_facts(facts_path: str) -> "dict | None":
    """事实文件里**已经存过**的精简画像；没有 / 读不出 / 不是对象 ⇒ None（⛔ 绝不抛）。"""
    if not facts_path or not Path(facts_path).is_file():
        return None
    try:
        facts = json.loads(Path(facts_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return aj_checks.sample_compact_from_facts(facts)


def _same_sample_fingerprint(old: dict, path: str) -> bool:
    """事实里那份画像说的是不是**同一支样片**（路径 + 字节数 + mtime_ns，与帧缓存同一把尺）。

    ⛔ 诚实边界与 `frame_fingerprint` 逐字相同：内容换了、但那三个量被原样保留 ⇒ 认不出来。
    """
    try:
        want = frame_fingerprint(path)
    except OSError:
        return False
    got = (old.get("sample") or {}).get("fingerprint")
    if not isinstance(got, dict):
        return False
    return all(got.get(k) == want.get(k) for k in ("path", "size", "mtime_ns"))


# ── ⭐ §23.154（L3）画像的**跨会话缓存**：`aj-sample-cache/<指纹>.json` ────────────────────────
# 为什么要它（实测口径）：画像一次 1~3 s（`大样片.mp4` 187.5 s 更久），而**同一支样片会被反复点**：
#   用户今天说「照样片 A」，明天说「还是照 A」—— 昨天的算完了，今天却从头再算一遍 ✗。
# 与语音缓存**同一套三级复用链**：事实里已有且指纹一致 → 缓存文件 → 真画像（算完回写两处）。
# ⛔ 缓存 key 里必须带 `SAMPLE_ENGINE`：算法/阈值一改，旧结果就不能再冒充新结果（有血的教训）。

def sample_cache_root(facts_path="") -> Path:
    """画像缓存目录 = `<同一个 home>/aj-sample-cache`（与 aj-speech / aj-frames 同级、同一套 home 推导）。"""
    return frames_root(facts_path).parent / SAMPLE_CACHE_DIR_NAME


def sample_cache_key(path) -> str:
    """指纹 ＋ **引擎标识** ⇒ sha1 前 16 位（`aj-sample-cache/<key>.json` 的文件名）。"""
    fp = frame_fingerprint(path)
    raw = f"{fp.get('path')}|{fp.get('size')}|{fp.get('mtime_ns')}|{SAMPLE_ENGINE}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def read_sample_cache(path, facts_path="") -> "dict | None":
    """读缓存（⛔ 绝不抛）：命中且**指纹仍然一致** ⇒ 返回画像；否则 None（当作没缓存）。"""
    try:
        key = sample_cache_key(path)
        f = sample_cache_root(facts_path) / f"{key}.json"
        if not f.is_file():
            return None
        data = json.loads(f.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or not data.get("rhythm"):
            return None
        # ⚠️ 双保险：文件名已经是指纹，但**盘上那份**自己声明的指纹也要对（防手工拷贝/改名）
        if not _same_sample_fingerprint(data, path):
            return None
        if not _compact_fresh(data):          # next51：旧画像没有 `transitions.refine` ⇒ 重算
            return None
        return data
    except Exception:                                             # noqa: BLE001
        return None


def write_sample_cache(path, compact: dict, facts_path="") -> "str":
    """写缓存（原子、⛔ 不抛）：返回文件路径，失败返回空串。"""
    try:
        root = sample_cache_root(facts_path)
        root.mkdir(parents=True, exist_ok=True)
        f = root / f"{sample_cache_key(path)}.json"
        tmp = f.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(compact, ensure_ascii=False, indent=1),
                       encoding="utf-8-sig")
        os.replace(tmp, f)
        return str(f)
    except Exception:                                             # noqa: BLE001
        return ""


def sample_speech_summary(cues, audio_s=None) -> dict:
    """`cues` → 样片的**语音维度**（纯函数，可单测）：字幕节奏的四个量。

    为什么样片需要这四个数：**「同款」最容易被忽略的一维就是字幕节奏** —— 样片一条字幕挂 2 s
    还是 8 s，成片照着做才像；而段均/刀速只看画面。
    ⛔ 只统计已识别出的人声（`cues` 为空 ⇒ `available=False`，⛔ 不拿 0 冒充"没有口播"）。
    """
    spans = []
    chars = 0
    for c in (cues or []):
        if not isinstance(c, dict):
            continue
        try:
            a, b = float(c.get("start_s")), float(c.get("end_s"))
        except (TypeError, ValueError):
            continue
        if b <= a:
            continue
        spans.append(b - a)
        chars += len(str(c.get("text") or "").strip())
    if not spans:
        return {"available": False, "why": "样片没跑过语音识别（或没识别出人声）⇒ 字幕节奏不可比"}
    spans.sort()
    speech_s = round(sum(spans), 3)
    mid = spans[len(spans) // 2] if len(spans) % 2 else (spans[len(spans) // 2 - 1] + spans[len(spans) // 2]) / 2.0
    return {
        "available": True,
        "source": "asr",
        "cue_count": len(spans),
        "cue_median_s": round(mid, 3),
        "cue_max_s": round(spans[-1], 3),
        "cue_min_s": round(spans[0], 3),
        "speech_s": speech_s,
        "chars": chars,
        "cps": round(chars / speech_s, 2) if speech_s > 0 else None,
        "speech_ratio": (round(speech_s / float(audio_s), 3)
                         if isinstance(audio_s, (int, float)) and float(audio_s) > 0 else None),
        "basis": ("四个量都从**识别出的字幕段**直接算（`cues` 的秒数）；"
                  "`cue_median_s`/`cue_max_s` 是「同款字幕节奏」的唯一可比项"),
    }


def sample_speech_from_facts(facts_path, path) -> "dict | None":
    """事实里**同一支样片**的语音维度（它得先被语音识别过）。⛔ 读不出 ⇒ None（不猜）。"""
    if not facts_path or not Path(facts_path).is_file():
        return None
    try:
        data = json.loads(Path(facts_path).read_text(encoding="utf-8-sig"))
    except Exception:                                             # noqa: BLE001
        return None
    try:
        want = str(Path(path).resolve())
    except OSError:
        want = str(path)
    for m in (data.get("materials") or []):
        if not isinstance(m, dict):
            continue
        try:
            if str(Path(m.get("path") or "").resolve()) != want:
                continue
        except OSError:
            continue
        sp = m.get("speech") or {}
        if not sp.get("has_speech"):
            return None
        out = sample_speech_summary(sp.get("cues") or [], audio_s=sp.get("audio_s"))
        return out if out.get("available") else None
    return None


# ⭐ §23.131（F9/G1，2026-10-27 真机用例 6）：给「**照样片**」这种**没给路径**的说法兜底 ✓ ——
#   真机那一轮模型只好**去读图**才知道样片是什么 ✗，而它读的 3 张帧**不在发放清单里** ✗
#   ⇒ 「看不到样片内容」与「读图越界」是同一个病的两面 ✓（这一支解决前一半 ✓）。
#   ⛔ 仍然**只认**素材夹里**唯一**一支名字带样片的文件 ✗（两个以上照旧说分不清 ✓ 不挑第一个 ✗）。
def _facts_folder_videos(facts_path: str) -> "list[str]":
    """事实里**素材夹内**的视频绝对路径（读不出 ⇒ 空表 ✓ ⛔ 绝不抛 ✗）。"""
    if not facts_path or not Path(facts_path).is_file():
        return []
    try:
        facts = json.loads(Path(facts_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    out = []
    for m in (facts.get("materials") or []):
        p = str((m or {}).get("path") or "")
        if not p or p in out:
            continue
        exts = tuple(str(e).lower() for e in aj_checks.SAMPLE_EXT)
        if str((m or {}).get("kind") or "") == "video" or p.lower().endswith(exts):
            out.append(p)
    return out


def _facts_materials_list(facts_path: str) -> "list[dict]":
    """事实里的素材对象列表（承载量解析用；读不出 ⇒ 空表，⛔ 绝不抛）。"""
    if not facts_path or not Path(facts_path).is_file():
        return []
    try:
        facts = json.loads(Path(facts_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    return [m for m in (facts.get("materials") or []) if isinstance(m, dict)]


def _authoritative_request(facts_path: str, request_text: str) -> str:
    """承载量应看**用户原话全文**，不是模型在命令行里复述的短句。

    真机：用户说「…15 秒同款，只用 a/b/c/d 四段素材」，模型调 `--sample-request` 时只传了
    「照 … 剪一个 15 秒同款」⇒ 承载量只数到 1 个素材（还把样片自己算进去）。这里用同目录
    `aj-intent.json` 的权威原文自愈：**只在该短句确实是全文前缀时**替换，避免拿旧意图污染。
    """
    base = str(request_text or "")
    try:
        p = Path(facts_path).parent / "aj-intent.json"
        intent = json.loads(p.read_text(encoding="utf-8-sig"))
        text = str((intent or {}).get("text") or "").strip()
    except (OSError, ValueError):
        return base
    short = base.strip()
    if text and len(text) > len(short) and text.startswith(short):
        return text
    # 模型常把原话缩成「照 … 15 秒同款，快切 8 刀」：前缀相同、尾部自己补了一句
    # ⇒ 共同前缀够长且含素材/样片路径时，仍按权威全文算承载量（⛔ 不拿旧意图顶无关请求）。
    common = os.path.commonprefix([short, text])
    if len(common) >= 24 and (".mp4" in common.lower() or "样片" in common):
        return text
    return base


def sample_request_main(request_text, facts_out="") -> int:
    """`--sample-request "<用户原话>"`：从**用户原话**取样片路径 → 画像 → 写进事实新键 + 打同款要求。

    返回码只有三种含义：`0` 正常（**含"原话里没点名样片"这种常态**）、`2` 点名了但画像**不可得**
    （如实说 + 明说⛔别重试）、其余异常不产生新码。

    ⭐ 幂等：事实里已有 `sample` 且**指纹一致** → 复用那一份，⛔ 不重跑探针、⛔ 不重写事实
      （画像一次约 1~3s；同一轮里重复调用不该反复付这个钱）。
    ⛔ 原话里没点名样片 = **常态**，不是失败：不画像、⛔ 不拿素材夹里的某个视频顶替。
    """
    pick = aj_checks.parse_sample_path(request_text, folder_videos=_facts_folder_videos(facts_out))
    path = pick.get("path") or ""
    if pick.get("by_folder"):
        print("[SAMPLE] ⭐ 原话只说了「照样片」、**没给路径** ⇒ 按素材夹里**唯一**那支名字带样片的算："
              f"{pick['by_folder']}（有第二支名字带样片的文件时这一支**不会**生效 ✓）")
    if not path:
        print(f"[SAMPLE] 原话里没有可用的样片 → 本轮不画像（{pick.get('why')}）")
        if pick.get("missing"):
            print(f"[SAMPLE] 原话里出现过、但盘上不存在的：{'、'.join(pick['missing'][:3])}")
        print("[SAMPLE] ⛔ 不拿素材夹里的某个视频当样片；这一轮按「没有画像」照常剪")
        print("[SAMPLE] 提示：若素材夹还没扫过 → 先 `aj_rescan <目录>` 再**原样重跑一次**本命令；"
              "⛔ 别改用 `--sample` 代替（它只打印画像、**不写事实**）")
        return 0
    print(f"[SAMPLE] 原话里的样片 = {path}（{pick.get('why')}）")
    _t0 = time.time()
    # ⭐ §23.154（L3）：**语音维度**在写事实**之前**就要挂上（第一版挂在写之后 ⇒ 事实里永远没有它，
    #    实测抓到的就是这个：缓存命中了、`speech` 却没进 `sample` 键）。它不算画像本体
    #    （依赖事实里的识别结果，不是样片文件）⇒ ⛔ 不进缓存文件，只在装配时合并。
    _sp = sample_speech_from_facts(facts_out, path)
    old = sample_compact_in_facts(facts_out)
    cached = False
    if old is not None and _same_sample_fingerprint(old, path) and _compact_fresh(old):
        compact = dict(old)
        print("[SAMPLE] 画像未变（指纹 = 路径+字节数+mtime 三项一致）→ 复用事实里那一份，"
              "⛔ 没有重跑探针")
        _frames = probe_sample_opening_frames(path, facts_out)
        _changed = False
        if _frames:
            if compact.get("opening_frames") != _frames:
                compact["opening_frames"] = _frames
                _changed = True
        elif "opening_frames" in compact:
            compact.pop("opening_frames", None)
            _changed = True
        if _sp and compact.get("speech") != _sp:
            compact["speech"] = _sp
            _changed = True
        if _changed and facts_out:
            ok, msg = write_sample_into_facts(facts_out, compact)
            print(f"[SAMPLE-FACTS] {'OK' if ok else 'SKIP'} {msg}")
    else:
        # ⭐ §23.154（L3）：**跨会话缓存**（与语音同一套三级复用链）—— 昨天算过的样片，
        #    今天同一句「照样片」不该从头再算（画像一次 1~3 s，187 s 的长样片更久）。
        compact = read_sample_cache(path, facts_out)
        if compact is not None:
            cached = True
            compact = dict(compact)
            print(f"[SAMPLE] 命中跨会话缓存（aj-sample-cache/<指纹>.json，{(time.time() - _t0) * 1000:.0f} ms）"
                  "→ 复用，⛔ 没有重跑探针；下面会把它写进事实（脚本里就能拿到 AJ_SAMPLE）")
        else:
            try:
                port = sample_portrait(path)
            except ProbeUnavailable as exc:
                print(f"[ERROR] 样片画像不可得：{exc}")
                print("[SAMPLE] ⛔ 不要重试（同一条命令重跑只会得到同一句）→ 本轮按「没有画像」照常剪，"
                      "并在汇报里如实说一句「样片画像这次没取到」")
                return 2
            compact = compact_sample_profile(port)
            _written = write_sample_cache(path, compact, facts_out)
            if _written:
                print(f"[SAMPLE-CACHE] OK 画像已缓存（{Path(_written).name}，"
                      f"下次同一支样片 <0.2 s；算法一改 SAMPLE_ENGINE 就自动失效）")
        _frames = probe_sample_opening_frames(path, facts_out)
        if _frames:
            compact["opening_frames"] = _frames
        else:
            compact.pop("opening_frames", None)
        if _sp:
            compact["speech"] = _sp
        if facts_out:
            ok, msg = write_sample_into_facts(facts_out, compact)
            print(f"[SAMPLE-FACTS] {'OK' if ok else 'SKIP'} {msg}")
        else:
            print("[SAMPLE] ⛔ 没有事实文件路径（`--facts` 与 `$env:AJ_FACTS` 都没有）→ 画像不落盘，"
                  "脚本里也就拿不到 `AJ_SAMPLE`（下面的同款要求仍然有效）")
    _frames_n = len(compact.get("opening_frames") or [])
    if _frames_n:
        _f0 = (compact.get("opening_frames") or [{}])[0]
        _fdir = str(Path(_f0.get("file") or "").parent) if isinstance(_f0, dict) and _f0.get("file") else ""
        print(f"[SAMPLE] 开场帧 {_frames_n} 张（0–{SAMPLE_OPEN_SECONDS}s）→ read_image：{_fdir} 下 "
              f"{opening_frame_names(compact.get('opening_frames'))}")
    print(f"[SAMPLE] 本轮画像耗时 {(time.time() - _t0) * 1000:.0f} ms"
          f"（cached={'yes' if cached else 'no'}；语音维度={'有' if _sp else '无'}）")
    print(sample_profile_line(compact))
    reqs = sample_style_requirements(compact)
    print(f"同款要求（{len(reqs)} 条；尺度全部取自样片/成片自身，⛔ 本轮没有新拍任何审美阈值）"
          f"—— 这一轮按这些**方向**剪（密度/段数仍按内容与素材承载定）：")
    for line in reqs:
        print(line)
    _cap = sample_capacity_requirement(compact, _authoritative_request(facts_out, request_text),
                                       _facts_materials_list(facts_out))
    if _cap:
        print(_cap)
    print("⛔ 上面这些量是**参照**，不是目标；内容和素材承载优先。"
          "⚠️ 转场/花字/字幕的**具体名字与文字**不可得（见 `AJ_SAMPLE[\"not_available\"]`），⛔ 不许假装知道")
    return 0


# ── 汇总 ─────────────────────────────────────────────────────────────────────

def probe(paths, with_frames=True, with_beats=True, with_keyframes=False, facts_path="",
          with_speech=False) -> dict:
    """对一组素材做探测，返回 `{"materials": [...], "notes": [...], "beats": {...}}`。

    单个素材探测失败**不影响**其它素材（记进 notes），因为探针是"锦上添花"、
    绝不能把一次剪辑任务整体拖失败。

    ⭐ 2026-11-20 工作流重构：`with_keyframes` **默认 False**（模型用数字规划、编译器出草稿，
        画面帧不再进情况表 ⇒ 不再是"每轮必算"；要看某时刻的画面仍可 `--frames` 按需抽）。
        打开时的行为不变：抽 ≤4 张关键帧 + 文字块，指纹缓存复用。
    ⭐ §23.101：`facts_path` = 这次要写的事实文件 ⇒ **关键帧目录与它同一个 home**。
    ⭐ §23.152：`with_speech` **默认 False**（本函数不主动联网；要语音请走 `aj_rescan --speech` 那条**带许可判定**的路）——
        打开时**只**给素材追加 `speech` 键，其它字段一个字不动；⛔ 调用方负责确认未被显式关闭。
    """
    items, notes = [], []
    # ⛔ 同名素材（多目标 CLI：两个目录里有同名文件）会撞进同一个 `aj-frames/<素材名>/`，
    #    后一个抽帧会覆盖前一个 ⇒ 前一个注入的路径指向别的素材的画面（同一轮内的陈旧帧）。
    _names = [Path(str(p)).name for p in paths]
    dup_names = {n for n in _names if _names.count(n) > 1}
    # ── ① 还历史欠账：删掉旧兜底「改名让路」留下的 `aj-frames.stale*`（**真删**，删不动只记 note）
    # 不跟"本轮会不会抽帧"绑定：那些目录是纯垃圾，哪个 run 顺手发现就哪个 run 清。
    try:
        stale_done, stale_failed = purge_stale_dirs(facts_path)
        if stale_failed:
            notes.append(f"历史 .stale 目录清理失败（已跳过，不改名不让路）："
                         f"{'；'.join(stale_failed[:3])}")
        elif stale_done:
            notes.append(f"已清掉 {stale_done} 个历史 .stale 目录")
    except Exception as exc:                                        # noqa: BLE001
        notes.append(f"历史 .stale 目录清理异常（{type(exc).__name__}: {exc}）")
    # ── V2（§4.3 → §23.90 改契约）：**不再整棵树清空**，改成「按素材指纹判定复用」────────
    # §23.89 的整树清空是为了防「陈旧帧冒充当前素材」。指纹判据**比它更强**：只有
    # ①marker 指纹与当前素材完全相等 ②记下的每个帧都还能读 ⇒ 才复用，否则**先清本素材目录再重抽**
    # ⇒ 素材被换掉（同名不同内容）/ 换了目录运行 / 帧被删，全部走重抽，读不到上一份内容的帧；
    #   而没变过的素材直接复用（整轮抽帧 ~5.2s → ~0ms）。`clear_frames()` 保留给手工重置。
    # ⚠️ 材料不在本轮清单里的旧帧会留在盘上，但它们**不会被注入事实**（只有通过指纹校验的才注入）。
    for path in paths:
        try:
            meta = probe_meta(path)
            # ── §23.92 素材指纹（**增量补扫**的判据，`aj_rescan.py` 消费）────────────────
            # ⚠️ 与 V2 帧缓存用的是**同一个函数**（绝对路径 + 字节数 + mtime_ns）⇒ 概念与代码
            #    都只有一份。写进事实只是为了「下一次能判出这条有没有变」：判不出来就必须重扫
            #    （⛔ 宁可多扫一次，也不许拿旧事实冒充新素材）。
            # ⛔ 纯**附加**字段：不参与任何判据，气质/曲线/高光/静音段的数值一个字都不动。
            try:
                meta["fingerprint"] = frame_fingerprint(path)
            except OSError:
                pass                                        # stat 失败 ⇒ 不写指纹（下次照样重扫）
            if with_frames and meta["kind"] == "video":
                # ── V1（方案 §3）：曲线闸门两条（§23.97，见下方逐条注释）──────────────────
                # ⭐ §23.91：曲线**先算**（一次 ffmpeg），然后**同时**喂给两个消费方：
                #   ① 气质指标的取帧纪律（`probe_frames(curve=…)`，只借"哪几帧有内容"的时刻）
                #   ② 公开的 `visual` 事实（高光窗口/切点/pad_s —— 判定口径一字不改）
                curve, curve_err = None, None
                dur_s = meta["duration"] / 1_000_000
                # ⭐ §23.97：曲线闸门**拆成两条**（原来是单一 CURVE_MIN_SECONDS=5.0）：
                #   · ≥ CURVE_APPEARANCE_MIN_SECONDS(3.0) ⇒ 算曲线，**先满足气质取帧纪律**
                #     （3~5s 的黑头黑尾素材原来拿不到曲线 ⇒ `appearance_times` 走旧均匀口径
                #      ⇒ 气质指标被黑帧打偏；这与 §23.91 的缺陷同族，只是素材更短）；
                #   · ≥ CURVE_MIN_SECONDS(5.0) ⇒ 才把 `visual`（高光/切点/pad_s）发布进事实
                #     （公开口径已被用户验收 —— ⛔ 不扩散到短片去冒噪声风险）。
                # ⛔ < 3s（含极短/图片/音频）⇒ `curve` 仍是 None ⇒ 逐字节走旧口径，一次 ffmpeg 都不多跑。
                if dur_s >= CURVE_APPEARANCE_MIN_SECONDS:
                    try:
                        # 短片（<5s）用更密的 0.5s 步长：它**只**服务气质取帧（不发 visual），
                        # 而 1s 分辨率在 3~5s 素材上会粗到"没有第二个可用候选"（§23.97 实测）。
                        curve = probe_curve(path, meta["duration"],
                                            min_step=(CURVE_MIN_STEP_S if dur_s >= CURVE_MIN_SECONDS
                                                      else CURVE_APPEARANCE_STEP_S))
                    except ProbeUnavailable as exc:
                        curve_err = exc
                meta.update(probe_frames(path, meta["width"], meta["height"],
                                         duration_us=meta["duration"], curve=curve))
                # ⭐ 2026-11-20 工作流重构：逐帧数组只是抽帧过程的中间量（均值/极值已在
                #    brightness/sharpness/motion 里），**所有写事实的路径**（探针/重扫）都不带走。
                for _drop in ("sharpness_all", "motion_all"):
                    meta.pop(_drop, None)
                if curve is not None and dur_s >= CURVE_MIN_SECONDS:
                    visual = visual_from_curve(curve)
                    meta["visual"] = visual
                    if visual.get("pad_s"):
                        # §3.3 pad_s 升级：改取**窗口内**局部运动强度算出的缓冲。
                        # ⛔ 消费接口不变（仍是 materials[i]["pad_s"] 那一个数字）。
                        meta["pad_s"] = visual["pad_s"]
                if curve_err is not None and dur_s >= CURVE_MIN_SECONDS:
                    # ⛔ 短片（3~5s）的曲线只服务气质取帧：失败就静默回退旧口径 ——
                    #    「高光窗口缺席」对短片本来就不是事实缺失，不该往 notes 里刷噪声。
                    notes.append(f"{meta['name']}: 视觉曲线跳过（{curve_err}）")
                if meta.get("near_black"):
                    # ⛔ 如实说明：这三项接近 0 是**素材本身近黑**（曲线口径），不是抽样打偏；
                    #    反过来「有曲线却说抽样打过偏」的情形已被取帧纪律自动修掉（§23.91）。
                    notes.append(f"{meta['name']}: 抽到的帧全部近黑（曲线 luma<{APPEARANCE_NEAR_BLACK}）"
                                 f"—— 亮度/清晰度/色调 接近 0 是素材本身黑场，不是抽样打偏")
                # ── V2（方案 §4）：每条视频抽 ≤4 张关键帧（首/中/尾 + 高光中心）──────
                # ⭐ §23.90：素材没变 ⇒ 直接复用上次的帧（`keyframes_cached=True`、0 次 ffmpeg）。
                if with_keyframes and meta["duration"]:
                    try:
                        started_kf = time.time()
                        keyframes, times, cached = probe_keyframes(
                            path, meta["duration"] / 1_000_000,
                            (meta.get("visual") or {}).get("highlights") or [],
                            frame_dir_name(path, meta["name"], dup_names),
                            facts_path=facts_path)
                        if keyframes:
                            meta["keyframes"] = keyframes
                            meta["keyframe_times"] = times
                            meta["keyframes_cached"] = cached
                            meta["keyframes_ms"] = int((time.time() - started_kf) * 1000)
                            # ⭐ 2026-11-02（设计 §1）：关键帧文字块（复用样片画像同一判据，零 ffmpeg）。
                            #   失败只记 note（⛔ 绝不拖垮素材 —— 与关键帧同一个"锦上添花"纪律）。
                            try:
                                _tr = keyframe_text_regions(
                                    keyframes, times, meta["width"], meta["height"])
                                if _tr:
                                    meta["text_regions"] = _tr
                            except Exception as exc:                # noqa: BLE001
                                notes.append(f"{meta['name']}: 文字块检测跳过（{type(exc).__name__}: {exc}）")
                    except Exception as exc:                        # noqa: BLE001
                        # ⛔ 关键帧是锦上添花：任何失败都只记 note，**绝不**拖垮素材、更不 FAIL
                        notes.append(f"{meta['name']}: 关键帧跳过（{type(exc).__name__}: {exc}）")
            if with_beats:
                try:
                    _beats = probe_beats(path, with_envelope=True)
                    # ⭐ 2026-11-20 工作流重构：`energy_curve`（≤180 点 dBFS 包络）**不再进事实**
                    #    —— 规划只需要拍点/响度/静音这类结论性数字，逐桶曲线没有决策后果。
                    _beats.pop("loudness_dbfs", None)
                    meta["beats"] = _beats
                    # ⭐ L1 欠账：只解前 120s 的长素材要**如实标注覆盖范围**（⛔ 不让它冒充音轨长度）
                    annotate_beat_coverage(meta)
                except ProbeUnavailable as exc:
                    # ⛔ "没有音轨"不是错误，是个**事实**：ffmpeg 会报
                    #    `Output file does not contain any stream`。以前这条会以 note 形式
                    #    混进摘要吓人（2026-10-15 实测：11 个素材里 7 个无音轨文件全中）。
                    #    ⚠️ 别想用 `has_audio` 提前判断 —— 探针里**根本没有**这个字段（见 L87），
                    #    拿它当条件会把**所有**视频的节拍一起干掉（当天真踩过这个坑）。
                    if "does not contain any stream" in str(exc):
                        meta["no_audio"] = True
                    else:
                        notes.append(f"{meta['name']}: 节拍跳过（{exc}）")
            items.append(meta)
        except Exception as exc:                                # noqa: BLE001
            notes.append(f"{Path(str(path)).name}: 探测失败 {type(exc).__name__}: {exc}")
    # ── ⭐ 2026-10-31 真机：**缓存里已有的语音结论必须搬回事实**（纯本地读，0 上传）──────────
    #    真实链路：启动探测整份重写事实 → `speech` 消失；而 `speech_pending()` 因缓存命中判
    #    「都跑过了」⇒ 触发 B 再也不跑 ⇒ 口播信号（摘要行/规划/字幕提示）**静默消失** ✗。
    #    ⛔ 这不等于"重新识别"：没有缓存就什么都不写，仍由 `aj_rescan --speech` 按许可决定。
    if not with_speech:
        try:
            carry_speech_cache(items, facts_path)
        except Exception as exc:                            # noqa: BLE001
            notes.append(f"语音缓存带回失败（{type(exc).__name__}: {exc}）")
    # ── ⭐ §23.152 语音感知（默认关）：**只追加 `speech` 键**，其余字段一个字不动 ──────────
    #    ① 放在素材循环**之后**：先保证画面/节拍这些"零成本"事实已经拿到，语音是可选增量；
    #    ② 结果一律 advisory：识别不出、网络失败都只是 `speech.note`，⛔ 不进 notes（不吓人）。
    if with_speech:
        for meta in items:
            try:
                meta["speech"] = probe_speech(meta.get("path") or "", facts_path=facts_path,
                                              dur_s=meta.get("duration_s"))
            except Exception as exc:                            # noqa: BLE001
                meta["speech"] = {"has_speech": False,
                                  "note": f"asr-error: {type(exc).__name__}: {exc}"[:200]}
    total = sum(i.get("duration", 0) for i in items) / 1_000_000
    # ── §23.91②：本机已实体化的 BGM（只读缓存目录，~30ms 量级）────────────────────
    # ⭐ 放在素材循环**之后**：此时 pyJianYingDraft 已经 import 过（AudioMaterial 的首次
    #    导入成本 ~250ms 不会算到这条能力头上，实测边际 ~22ms/首）。
    # ⛔ 任何失败只会变成 `note`，绝不抛异常、绝不拖垮感知。
    local_bgm = discover_cached_bgm()
    return {
        "materials": items,
        "notes": notes,
        "local_bgm": local_bgm,
        "total_seconds": round(total, 3),
        "count": len(items),
        # ── §5 复杂度判定与分级（2026-10-22）：**素材侧**候选档（感知期能算的那一半）──
        # ⭐ 需求侧（时长/用途/调性词、取舍空间）在**拿到用户原话时**才算（`aj_rescan.py --grade`
        #    与执行期 `aj_run.py`），因为感知期还没有需求 —— ⛔ 不猜，也不让模型自己估。
        "grade": aj_checks.grade_materials(items),
    }


def collect(targets) -> "list[Path]":
    """把"目录或文件"参数摊平成素材文件列表（目录只取**一层**，不递归）。"""
    out = []
    for t in targets:
        p = Path(t)
        if p.is_dir():
            for child in sorted(p.iterdir()):
                if child.is_file() and child.suffix.lower() in (VIDEO_EXT | AUDIO_EXT | IMAGE_EXT):
                    out.append(child)
        elif p.is_file():
            out.append(p)
    return out


SILENT_RMS = 0.002               # 判"近乎静音"的 RMS 门限（实测 s2 远低于它、s1 远高于它）
SUMMARY_LIMIT_BYTES = 2048       # ⛔ 硬上限（清单 §4.3）：摘要每步重发，写满就变成成本怪兽
BEGIN_MARK = "<!-- AJ-PERCEPTION:BEGIN 由 AJ 调用方自动生成，本区块请勿手改 -->"
END_MARK = "<!-- AJ-PERCEPTION:END -->"

# ── ⭐ §23.111 单位图例（**固定段**：进 `assemble()` 的尾段 ⇒ Tier 3 的"最肥先丢"动不了它）──
# ⛔ 为什么必须常驻：事务里的字段**混着两种单位**（`materials[].duration` 是微秒、`total_seconds`
#    是秒），而**单位此前无处写明** ⇒ 真机实测（§23.110）：模型把 `duration` 当秒用 ⇒ 切片起点
#    算成 2,500,000 s（那其实是 2.5 s 的微秒数）⇒ `material_too_short` ⇒ **22 步单位考古**，
#    中途还误判成"我的 edit 没生效"、之后 20 次 edit 全落在错文件上 ✗。
# ⭐ 逐字段写单位（`duration` / `duration_s` / `ms` / `keyframes_ms` 各自的语义 + 曲线时刻规则 +
#    "`visual` 根本没有 `t0`"），因为"格式合法 ≠ 数正确"：`tim("2500000s")` 语法完全合法，
#    错的是**数** ⇒ 只教格式纪律救不了，必须把单位写在字段旁边。
SUMMARY_UNITS_LINE = (
    "- ⛔ 单位：`duration`=**微秒**（`13800000`=13.8s）｜`duration_s`=**秒**｜"
    "`visual.ms`/`keyframes_ms`=**毫秒**（耗时，非时刻）｜曲线第 i 点时刻=i×`step_s`"
    "（⛔ 没有 `t0` 字段）⇒ 时长写 `\"13.80s\"`，⛔ 别把微秒数当秒"
)


def _is_silent(m: dict) -> bool:
    beats = m.get("beats") or {}
    rms = beats.get("rms")
    return rms is not None and float(rms) < SILENT_RMS


# ── Tier 1 的两行新事实（方案 §2.3 / §3.4）──────────────────────────────────
SUMMARY_VISUAL_LIMIT = 2         # 每行最多点名几个素材（一行不许把 2 KB 预算吃掉）
SUMMARY_LINE_BYTES = 300         # 单行的字节帽（超长文件名/超多窗口时兜底）


def silence_summary_line(mats, limit=SUMMARY_VISUAL_LIMIT) -> str:
    """`静音段：x.mp4 3 段共 12.4s`（方案 §2.3）。

    ⛔ 只列**视频**素材：BGM 的脉冲间隙不是"该删的废话段"——与"节拍只列 BGM"同一条分级纪律；
       音频素材的静音段照样在 `AJ_FACTS` 里（零 token 通道不丢任何事实）。
    ⛔ 只列前 `limit` 个（按静音总时长降序）：这是 durable context，一行=每步都重发。
    """
    rows = []
    for m in mats:
        if m.get("kind") != "video":
            continue
        segs = (m.get("beats") or {}).get("silence_segments") or []
        total = sum(float(s[1]) - float(s[0]) for s in segs
                    if isinstance(s, (list, tuple)) and len(s) == 2)
        if segs and total > 0:
            rows.append((total, f"`{m.get('name')}` {len(segs)} 段共 {total:.1f}s"))
    if not rows:
        return ""                       # 字段缺席 = 事实陈述，**绝不产出行**
    rows.sort(key=lambda kv: -kv[0])
    text = "- 静音段（口播/录屏类先删掉再谈节奏）：" + "、".join(t for _v, t in rows[:limit])
    if len(rows) > limit:
        text += f"，其余 {len(rows) - limit} 个见 AJ_FACTS"
    while len(text.encode("utf-8")) > SUMMARY_LINE_BYTES and limit > 1:
        limit -= 1
        text = ("- 静音段（口播/录屏类先删掉再谈节奏）："
                + "、".join(t for _v, t in rows[:limit]) + f"，其余 {len(rows) - limit} 个见 AJ_FACTS")
    return text


def highlight_summary_line(mats, limit=SUMMARY_VISUAL_LIMIT) -> str:
    """`高光段：s1 12.3~15.1/22.0~24.4`（方案 §3.4）—— 视频版 climax_window。

    ⛔ 没有 `visual.highlights` 的素材**一个字都不提**（均匀/平稳素材没有运动型高光，
       字段缺席就是那个事实；见方案 §3.3 保守性约束）。
    """
    rows = []
    for m in mats:
        if m.get("kind") != "video":
            continue
        wins = (m.get("visual") or {}).get("highlights") or []
        if not wins:
            continue
        peak = max(float(w.get("peak") or 0) for w in wins)
        spans = "/".join(f"{float(w['start']):.1f}~{float(w['end']):.1f}" for w in wins[:3])
        rows.append((peak, f"`{m.get('name')}` {spans}"))
    if not rows:
        return ""
    rows.sort(key=lambda kv: -kv[0])
    text = "- 高光段（画面最动/最该给记忆点的位置，含前后缓冲）：" + "、".join(t for _v, t in rows[:limit])
    if len(rows) > limit:
        text += f"，其余 {len(rows) - limit} 个见 AJ_FACTS"
    while len(text.encode("utf-8")) > SUMMARY_LINE_BYTES and limit > 1:
        limit -= 1
        text = ("- 高光段（画面最动/最该给记忆点的位置，含前后缓冲）："
                + "、".join(t for _v, t in rows[:limit]) + f"，其余 {len(rows) - limit} 个见 AJ_FACTS")
    return text


def speech_summary_line(materials, limit=3) -> str:
    """`- 语音：有口播 2 个共 121.1s（…）` —— 固定段，只在**真有口播**时产出一行。

    ⛔ 无线索（一条都没识别出人声）⇒ **一个字都不产**（字段缺席即事实）；
    ⛔ 一行、字节帽与其它事实行一致：只留"能改变决策"的数（个数/总时长/点名），
    明细（每段的起止与文本）在 `AJ_FACTS["materials"][i]["speech"]` 里零 token 自取。
    """
    voiced = [m for m in (materials or []) if (m.get("speech") or {}).get("has_speech")]
    if not voiced:
        return ""
    total = sum(float((m.get("speech") or {}).get("speech_s") or 0) for m in voiced)
    names = "、".join(f"`{m.get('name')}`" for m in voiced[:limit])
    more = f" 等 {len(voiced)} 个" if len(voiced) > limit else ""
    chars = sum(int((m.get("speech") or {}).get("chars") or 0) for m in voiced)
    return (f"- 语音：有口播 {len(voiced)} 个共 {total:.1f}s / {chars} 字（{names}{more}）"
            f"—— 分段＝自然停顿，字幕用 `import_srt`；明细见 `AJ_FACTS`")


def local_bgm_summary_line(bgm, limit=2) -> str:
    """`- 本机可用 BGM（剪映缓存里已下好的）：1 首 —— …`（§23.91②）。

    ⛔ **0 首 ⇒ 一个字都不产**（字段缺席即事实）；⛔ 一行、且与其它事实行同一个字节帽。
    """
    songs = [s for s in ((bgm or {}).get("songs") or []) if s.get("audio")]
    while songs and limit >= 1:
        parts = []
        for s in songs[:limit]:
            name = s.get("name") or (f"id {s['id']}" if s.get("id")
                                     else Path(str(s["audio"])).name)
            dur = f"{float(s['duration_s']):.1f}s " if s.get("duration_s") else ""
            # ⭐ #36（§23.136 ✓）：卡点那行**只留"能改变决策"的两个数** ✓（点数 × 间隔 ⇒ 模型直接算出
            #    "每 2 拍一刀 = 1.34s"✓ 真机上它就是这么切的 ✓）＋**一个指针** ✓；**全部时刻**留在
            #    `AJ_FACTS["local_bgm"]` 的 `beat_times_ms` 里 ✓（零 token ✓ 直接迭代 ✓）。
            #    ⛔ 不在这里铺前几个时刻 ✗：真数据实测整块注入 **2011 B / 硬上限 2048 B**（只剩 37 B ✗）
            #    ⇒ 这行每多 10 B，就少一分"多加一个素材行"的余地 ✓（超限＝**整块拒写** ✗✗）。
            _times = s.get("beat_times_ms") or []
            _iv = s.get("beat_interval_ms")
            if s.get("beat_taps") and _times and _iv:
                taps = f"卡点×{s['beat_taps']}（间隔≈{_iv / 1000.0:.2f}s）"
            else:
                taps = f"卡点×{s['beat_taps']}" if s.get("beat_taps") else "无卡点数据"
            parts.append(f"`{name}` {dur}{taps}")
        more = f"，其余 {len(songs) - limit} 首见 AJ_FACTS" if len(songs) > limit else ""
        text = (f"- 本机可用 BGM：{len(songs)} 首 —— "
                + "、".join(parts) + more
                + '；`songs[i].audio` / `beat_times_ms` 见 `AJ_FACTS["local_bgm"]`')
        if len(text.encode("utf-8")) <= SUMMARY_LINE_BYTES or limit == 1:
            return text
        limit -= 1
    return ""


def grade_summary_line(grade) -> str:
    """`- 分级：11 段/140.4s/冲突 画幅·色调·节奏 ⇒ T2候选 …`（§5 分级器，2026-10-22）。

    ⭐ 这一行是**素材侧**结论（感知期就算得出来），它同时承担两件事：
      · 「默认快」：素材少且一致 ⇒ 直接告诉模型这轮是 T0 候选，**不必再问调用方**；
      · 「升级要告知」（§5.4）：素材多/冲突 ⇒ 立刻把升级事实摆出来，别让长等待变成无反馈空白。
    ⛔ **需求侧**（时长/用途/调性、取舍空间）拿不到 ⇒ 最终档必须由调用方在**有原话时**算：
       `aj_rescan.py --grade "<用户原话>"`（也是**读图许可**的唯一来源，见 SKILL §6.6）。
    ⛔ 与其它事实行同一个字节帽（超长兜底），且**放在 body 里**（Tier 3 可丢，别顶破 2 KB 硬上限）。
    """
    if not isinstance(grade, dict):
        return ""
    bad = [k for k, v in (grade.get("conflict_detail") or {}).items() if v]
    tail = ("冲突 " + "·".join(bad)) if bad else "无冲突"
    text = (f"- 分级：{grade.get('clips')} 段/{grade.get('seconds')}s/{tail} ⇒ "
            f"**{grade.get('tier_hint')}**（只有 T2 给读图许可）；最终档·耗时用 "
            f"`aj_rescan.py --grade \"<原话>\"`")
    return text if len(text.encode("utf-8")) <= SUMMARY_LINE_BYTES else ""


def render_summary(res: dict, materials_dir: str = "", deps: str = "ok", deps_reason: str = "") -> str:
    """把探测结果渲染成 `AGENTS.md` 的摘要区块（清单 §4.3 的 5 行形态 + 逃生口 + deps 行）。

    ⛔ 刻意写得极短：这是 durable context、**每步重发**（清单 §3 通道 A 的警告）。
    细节永远不进这里 —— 要细节就去层①（脚本）或 `AJ_FACTS`（零 token）。

    2026-10-16 分级摘要（30 素材实测教训：旧实现"装不下就逐条砍"，30 个素材只列出
    12 个、藏 18 个 —— 模型等于半盲：看不见的素材要么自己探测（白烧调用）要么漏用）。
    三级形态（路线图口径：**关键异常全列 + 常规素材折叠 + 节拍只列 BGM**）：
      · Tier 1 全明细：素材少时的**原有形态**（装得下就走这条路，输出与旧版逐字节一致
        —— live 的 11 素材场景 2028B/2048B 不受影响）。
      · Tier 2 异常清单：装不下时**不再逐条列**，改为「异常点名 + 常规折叠」——
        模糊/过曝欠曝/非标 16:9/近乎静音/无音轨/图片**逐个点名**（它们直接决定选段
        与弃用决策，漏一个就是坏选择）；常规素材折叠成分辨率分布/时长极值/画质 top
        （"选高光/选封面"的信号）；节拍只列 BGM（与 aj_run._bgm_beats 网格同口径）。
        同样字节数承载的**决策信息量**远大于多列几行素材名。
      · Tier 3 病态兜底：Tier 2 仍超（超长路径/超长文件名）就按优先级从**头**丢 bullet；
        末两条（图片警告、AJ_FACTS 指针）是安全网，永不丢。仍超交给 `write_summary`
        拒写 —— 与旧行为一致的硬护栏。
    """
    mats = res.get("materials") or []
    vids = [m for m in mats if m.get("kind") == "video"]
    total = res.get("total_seconds")

    def loudness(m) -> str:
        """响度（dBFS）。探针为了判"静音"本来就算过 RMS，但以前只放在事实里没进摘要 ——
        于是"把最响的那段剪出来"这类需求，模型得自己抽轨+测 RMS，白花 5 次调用
        （2026-10-15 L7 实测：它量到 loud.mp4 −11.54dBFS，与这里 20log10(0.2648) 完全一致）。"""
        import math                                                  # noqa: PLC0415
        rms = (m.get("beats") or {}).get("rms")
        return f" {20 * math.log10(rms):.1f}dB" if rms and rms > 0 else ""

    def rows_for(shown: list) -> list:
        rows = []
        for m in shown:
            # ⭐ §23.152：**有口播就在素材行尾追加**（⛔ 不新增行 —— 摘要 2048 B 是硬上限）
            sp = m.get("speech") or {}
            voice = (f"  · 口播 {float(sp.get('speech_s') or 0):.1f}s"
                     if sp.get("has_speech") else "")
            if m.get("kind") == "image":
                rows.append(f"- `{m['name']}`  [图片]  {m['width']}×{m['height']}  "
                            f"**无真实时长，入轨必须手工给秒数**")
            elif m.get("kind") == "video":
                ratio = "" if m["width"] * 9 == m["height"] * 16 else "  **非标准 16:9**"
                if m.get("no_audio"):
                    audio = "**无音轨**"
                elif _is_silent(m):
                    audio = "近乎静音"
                else:
                    audio = "有音轨" + loudness(m)
                rows.append(f"- `{m['name']}`  {m['width']}×{m['height']}{ratio}  "
                            f"{m['duration'] / 1_000_000:.2f}s  {audio}{voice}  "
                            f"亮度 {m.get('brightness', '-')}  "
                            f"清晰度 {m.get('sharpness', '-')}")
            else:
                rows.append(f"- `{m['name']}`  [音频]  {m['duration'] / 1_000_000:.2f}s"
                            f"{loudness(m)}{voice}")
        return rows

    def verbose_body(shown: list, omitted: int) -> list:
        out = rows_for(shown)
        # ⚠️ §5 的分级行**不在这里**：它在 `assemble()` 的固定段（Tier 3 丢不到它，见那里的注释）。
        if omitted:
            out.append(f"- …还有 **{omitted}** 个素材没列（用 `AJ_FACTS` 看全部，零 token）")
        # ── V0/V1 的两行（方案 §2.3 / §3.4）──────────────────────────────────
        # ⛔ **只进 Tier 1**：Tier 2 折叠态不加（2 KB 纪律优先，细节在 AJ_FACTS 零 token 自取）。
        for line in (silence_summary_line(shown), highlight_summary_line(shown),
                     local_bgm_summary_line(res.get("local_bgm"))):
            if line:
                out.append(line)
        beats = {m["name"]: (m.get("beats") or {}).get("onsets") or [] for m in shown}
        beats = {k: v for k, v in beats.items() if v}
        if beats:
            # ⛔ 节拍点动辄几十个：摘要每步重发，这里只给"前 6 个 + 省略"，
            #    全量在 `AJ_BEATS` 注入里（零 token）—— 否则节拍会把素材行挤出上限。
            items = list(beats.items())[:2]
            shown_beats = "；".join(
                f"{k} {[round(o, 2) for o in v[:6]]}{'…' if len(v) > 6 else ''}"
                for k, v in items)
            out.append("- 节拍点(s)：" + shown_beats + ("；…" if len(beats) > 2 else ""))
        return out

    def _names(items: list, cap: int = 6, byte_cap: int = 200) -> str:
        """点名列表：数量+字节双帽（超长文件名场景靠字节帽兜住），尾部报省略数。"""
        parts: "list[str]" = []
        used = 0
        hidden = 0
        for m in items:
            piece = f"`{m['name']}`"
            if len(parts) >= cap or used + len(piece.encode("utf-8")) > byte_cap:
                hidden += 1
                continue
            parts.append(piece)
            used += len(piece.encode("utf-8"))
        text = "、".join(parts)
        if hidden:
            text += f"，其余 {hidden} 个见 AJ_FACTS"
        return text

    def compact_body() -> "list[str]":
        """Tier 2 的正文 bullet（2026-10-16 路线图版：**异常清单优先**）。

        用户口径：「关键异常全列 + 常规素材折叠 + 节拍只列 BGM」。理由：异常（糊/黑/无音轨/
        非标尺寸/图片）直接决定**选段与弃用**决策，漏一个 = 模型要么自己探测要么做出坏选择；
        常规素材的数字都在 AJ_FACTS 里零 token 可取，摘要里折叠成聚合行即可。
        Tier 3 的丢弃规则：常规行**最肥先丢**、⚠/⛔ 异常行最后才丢、末两条（图片警告、
        AJ_FACTS 指针）永保 —— 见 render_summary 尾部的 Tier 3 注释。
        """
        out = []
        # ⚠️ §5 的分级行**不在这里**（同上：固定段）。
        # ── 常规折叠（可丢区）────────────────────────────────────────────
        res_counts: "dict[tuple[int, int], int]" = {}
        for m in vids:
            key = (int(m.get("width") or 0), int(m.get("height") or 0))
            res_counts[key] = res_counts.get(key, 0) + 1
        if res_counts:
            parts = "、".join(f"{w}×{h}×{c}个" for (w, h), c in
                             sorted(res_counts.items(), key=lambda kv: -kv[1]))
            out.append(f"- 视频分辨率：{parts}（画幅应与素材一致）")
        ds = [m.get("duration", 0) / 1_000_000 for m in vids]
        if ds:
            spread = "全同" if max(ds) - min(ds) < 0.005 else f"{min(ds):.2f}~{max(ds):.2f}s"
            longest = max(vids, key=lambda m: m.get("duration", 0))
            out.append(f"- 视频时长：{spread} ｜ 最长 `{longest['name']}`"
                       f"（{longest.get('duration', 0) / 1_000_000:.2f}s）")
        # 画质极值：抽帧关掉/失败时字段缺失 ⇒ 全缺整条跳过，缺一半按有的算
        sharps = [(m.get("sharpness"), m) for m in vids if m.get("sharpness") is not None]
        brights = [(m.get("brightness"), m) for m in vids if m.get("brightness") is not None]
        parts = []
        if sharps:
            vals = [v for v, _ in sharps]
            if max(vals) == min(vals):
                parts.append(f"清晰度 {vals[0]:g}（全同）")
            else:
                rankable = [(v, m) for v, m in sharps if not aj_checks.material_has_text(m)]
                top = sorted(rankable or sharps, key=lambda kv: -kv[0])[:3]
                parts.append("清晰度最高 " + "、".join(f"`{m['name']}`({v:g})" for v, m in top)
                             + ("（带字素材不参与排名）" if len(rankable) < len(sharps) else ""))
        if brights:
            vals = [v for v, _ in brights]
            if max(vals) == min(vals):
                parts.append(f"亮度 {vals[0]:g}（全同）")
            else:
                hi = max(brights, key=lambda kv: kv[0])
                lo = min(brights, key=lambda kv: kv[0])
                parts.append(f"亮度最亮 `{hi[1]['name']}`({hi[0]:g})、最暗 `{lo[1]['name']}`({lo[0]:g})")
        if parts:
            out.append("- 画质：" + " ｜ ".join(parts))
        dirty = [m for m in vids
                 if aj_checks.material_has_text(m) or aj_checks.material_has_speech(m)]
        if dirty:
            out.append(f"- ⚠ 画面疑似带文字/人声（同款蒙太奇优先干净 B-roll）：{_names(dirty)}")
        # ── 关键异常全列（2026-10-16 用户口径：一个不漏）──────────────────
        # 模糊/平坦：**相对判据** —— 清晰度 < 队列中位数×0.15（素材彼此可比，不受
        # 内容风格影响绝对阈值；全同素材（many30 压测）不会误报）。样本 <3 个
        # 时中位数无意义，跳过该判据（宁漏报不误报）。
        if len(sharps) >= 3:
            svals = sorted(v for v, _ in sharps)
            median = svals[len(svals) // 2]
            blurry = [m for v, m in sharps if v < median * 0.15]
            if blurry:
                out.append(f"- ⚠ 模糊/平坦（低清晰度，慎作主画面）：{_names(blurry)}")
        overexposed = [m for v, m in brights if v > 252]
        underexposed = [m for v, m in brights if v < 3]
        if overexposed or underexposed:
            both = [m for m in overexposed] + [m for m in underexposed if m not in overexposed]
            out.append(f"- ⚠ 过曝/欠曝（近乎全白/全黑，慎作主画面）：{_names(both)}")
        odd = [m for m in vids if (m.get("width") or 0) * 9 != (m.get("height") or 0) * 16]
        if odd:
            out.append(f"- ⛔ 非标准 16:9：{len(odd)} 个（{_names(odd)}）—— 竖素材别配横画布")
        no_audio = [m for m in vids if m.get("no_audio")]
        silent = [m for m in vids if _is_silent(m)]
        if no_audio or silent:
            bits = []
            if no_audio:
                if len(no_audio) == len(vids):
                    bits.append(f"{len(no_audio)}/{len(vids)} 无音轨（全部）")
                else:
                    bits.append(f"{len(no_audio)}/{len(vids)} 无音轨（{_names(no_audio)}）")
            if silent:
                bits.append(f"{len(silent)} 近乎静音（{_names(silent)}）")
            out.append("- ⚠ 视频音轨：" + " ｜ ".join(bits))
        # 节拍：**只列 BGM**（与 aj_run._bgm_beats 同口径：优先 kind==audio，没有
        # 音频素材才退化到最密的那个）。拍点数值模型用 AJ_BEATS["名"] 取（零 token），
        # 与 json_beat_sync 报错文案教的做法一致。视频素材的零散 onset 不进摘要
        # —— 它们不作卡点网格，列出来只会把素材行挤出预算。
        beat_mats = [m for m in mats if (m.get("beats") or {}).get("onsets")]
        if beat_mats:
            aud_beats = [m for m in beat_mats if m.get("kind") == "audio"] or beat_mats
            grid = sorted(aud_beats,
                          key=lambda m: -len((m.get("beats") or {}).get("onsets") or []))
            parts = "、".join(f"`{m['name']}`（{len((m.get('beats') or {}).get('onsets') or [])} 拍）"
                              for m in grid[:2])
            more = f" 等 {len(grid)} 个" if len(grid) > 2 else ""
            out.append(f"- 节拍/BGM：{parts}{more}｜拍点 `AJ_BEATS`（只认 BGM）")
        # ⚠️ 2026-10-27（§23.135 ✓ 真机实测）：本机 BGM 那行**原来在这里** ✗ ⇒ 它 178 B，是常规行里
        #    **最肥的之一** ⇒ 被 Tier 3「最肥先丢」丢掉了 ✗✗（真机 `AGENTS.md` 22 行里一个字都没有 ✗
        #    ⇒ 模型据此答「本机只有 1 个音频」✗，而事实里明明有 1 首 144.0s 带 210 拍点的 ✓）。
        #    ⭐ 与 §5 分级器那条教训同因（见 assemble 里 grade 那段注释 ✓）⇒ 已挪进**固定段** ✓（见 assemble ✓）。
        auds = [m for m in mats if m.get("kind") == "audio"]
        # ⭐ §23.152：把「有口播」**并进这一行**（⛔ 不新增一行 —— 摘要硬上限 2048 B，
        #    常规段实测只剩几十字节余量，新增一行会把素材行挤掉 ✗）。字节几乎不增。
        voiced = [m for m in mats if (m.get("speech") or {}).get("has_speech")]
        if auds or voiced:
            t = sum(m.get("duration", 0) for m in auds) / 1_000_000
            if voiced:
                sy = sum(float((m.get("speech") or {}).get("speech_s") or 0) for m in voiced)
                out.append(f"- 音频 {len(auds)} 个 {t:.1f}s ｜ 有口播 {len(voiced)} 个 "
                           f"{sy:.1f}s（明细见 AJ_FACTS）")
            else:
                out.append(f"- 音频 {len(auds)} 个，共 {t:.1f}s（响度/节拍明细见 AJ_FACTS）")
        imgs = [m for m in mats if m.get("kind") == "image"]
        if imgs:
            out.append(f"- ⛔ 图片 {len(imgs)} 个（{_names(imgs)}）："
                       "**无真实时长，入轨必须手工给秒数**")
        out.append("- 每个素材的精确数字都在 `AJ_FACTS[\"materials\"]` 里（零 token，直接迭代）；"
                   "脚本外要看宽高/亮度/高光就 `aj_rescan.py --materials`（⛔ 别读 aj-facts.json 原文）")
        return out

    def assemble(body: list) -> str:
        out = [BEGIN_MARK, "", "## 当前素材（调用方预扫描 · 直接采用，不要重新探测）", ""]
        if materials_dir:
            out.append(f"- 目录：`{materials_dir}` ｜ {len(vids)} 个视频 / {len(mats)} 个素材，"
                       f"总时长 {total} s")
        # ── §5 分级器（2026-10-22）：放**固定段**（不进 body）⇒ Tier 3 的「最肥先丢」动不了它 ──
        # ⛔ 实测教训：先放进 body[0]，11 素材时它 208 B 是**最肥的常规行** ⇒ Tier 3 第一次丢就是它，
        #    摘要里一个字都留不下（"默认快 / 升级要告知"的唯一注入信号静默消失）。
        #    它与「已注入 DRAFT_FOLDER/AJ_FACTS」那几条同性质：**每步都必须看到**，故同列固定段。
        _g = grade_summary_line(res.get("grade"))
        if _g:
            out.append(_g)
        # ⭐ §23.91② ＋ 2026-10-27（§23.135 ✓ 真机实测）：本机可用 BGM 那行**也必须是固定段** ✓。
        #    ⛔ 它原先在 `compact_body()` 里 ✗ ⇒ 178 B 属常规行里"最肥的之一" ⇒ 被 Tier 3「最肥先丢」
        #    整行丢掉 ✗✗（真机 `AGENTS.md` 22 行里**一个字都没有** ✗ ⇒ 模型答「本机只有 1 个音频」✗，
        #    而 `AJ_FACTS.local_bgm` 里明明有 1 首 144.0s、带 210 个拍点 ✓）。
        #    与分级行同一个理由：**每步都必须看到** ✓（第 33 条待办的根因就是这个 ✓）。
        _b = local_bgm_summary_line(res.get("local_bgm"))
        if _b:
            out.append(_b)
        # ⭐ §23.152：**语音事实也进固定段** —— 理由与上面两条一字不差：它决定"要不要按句切、
        #    要不要挂字幕"，是**每步都必须看到**的决策信号；而且实测放常规段会被 Tier 3
        #    「最肥先丢」整行丢掉（真机 14 素材摘要 2006 B 里连音频行都没有 ✗）。
        _v = speech_summary_line(res.get("materials") or [])
        if _v:
            out.append(_v)
        out += body
        out += [
            "",
            "- 已注入：`DRAFT_FOLDER` / `AJ_FACTS` / `AJ_BEATS`（`{文件名:[拍秒]}`）"
            " / `AJ_SAMPLE`（样片画像） / `AJ_SPEC`（方案）—— 缺省 `None`"
            "⇒ **直接取用；不要自探测/glob/读执行器源码**；"
            # 2026-10-15 实测：上一轮的模板文件还在 ⇒ 模型想直接覆盖，被"没读过的文件不许改"拒掉，
            # 白花 1 次调用回读。这是本机策略，提前说一句最便宜。（§23.111 并进这一行：腾字节）
            "改已有文件先`读`（否则被拒）",
            # ⭐ §23.111 单位图例（固定段 ⇒ 永不被 Tier 3 丢；见 SUMMARY_UNITS_LINE 的注释）
            SUMMARY_UNITS_LINE,
            # ⛔ 2026-10-15 连续两轮真机都栽在这里：模型写成 `VideoSegment(..., start=...)`
            #    ⇒ TypeError ⇒ 白花"改脚本 + 重跑"两次调用。SKILL.md 写法本来就是对的，
            #    问题是模型想当然 —— 所以把这句放在**每步都会看到**的注入里。
            "- ⛔ 片段：`VideoSegment(素材, trange(\"0s\",\"1.7s\"))`（第 2 个位置参数，没有 `start=`）；"
            "转场/特效/滤镜/动画一律在 `add_segment()` **之前**挂（挂晚了是悬空引用）",
            "",
            "⛔ 逃生口：用户指定的目录/素材与上面不同 ⇒ 以用户指定的为准并重新探测，⛔ 不沿用上面的数字。",
            "",
        ]
        if deps and deps != "ok":
            out.append(f"- ⚠️ 环境：`AJ_DEPS_STATE={deps}`"
                       + (f" reason={deps_reason}" if deps_reason else "")
                       + "（安装退化，已按 D11 降级放行 —— 涉及缺失组件的需求要**先说明**）")
        out += [END_MARK, ""]
        return "\n".join(out)

    # ── 分级选择（见 docstring）──────────────────────────────────────────────
    # Tier 1：全明细装得下就走原路（输出与旧版逐字节一致）。
    text = assemble(verbose_body(list(mats), 0))
    if len(text.encode("utf-8")) <= SUMMARY_LIMIT_BYTES:
        return text
    # Tier 2：异常清单 + 常规折叠 —— 不再"藏 2/3 素材"，把同样字节数换成选段决策信号。
    body = compact_body()
    text = assemble(body)
    # Tier 3：仍超（病态：超长路径/文件名）⇒ **最肥先丢**（一次回收最多字节 ⇒ 丢最少条）。
    # 丢的优先级：常规折叠行（分辨率/时长/画质/节拍/音频）先丢，⚠/⛔ 异常行
    # （用户口径"一个不漏"）常规丢完才轮到；末两条安全网永不丢。
    # ⛔ 曾用"从头丢"：分辨率行恰好排第一 ⇒ 差 1 字节超限时最先被牺牲 ——
    #    而它是画幅绑定检查（assert_binding 检查行）的预告，丢了必多一轮失败返工
    #    （2026-10-16 T2W 回归用例当场抓住）。
    while len(text.encode("utf-8")) > SUMMARY_LIMIT_BYTES and len(body) > 2:
        droppable = [i for i in range(len(body) - 2)
                     if not body[i].startswith(("- ⚠", "- ⛔"))]
        if not droppable:
            droppable = list(range(len(body) - 2))   # 常规丢完，才轮到异常行
        if not droppable:
            break
        fattest = max(droppable, key=lambda i: len(body[i].encode("utf-8")))
        body.pop(fattest)
        text = assemble(body)
    return text


def atomic_write_text(path, text: str, bom: bool = False) -> None:
    """原子写：先在同一目录写「随机后缀兄弟文件」，再 `os.replace` 盖过去。

    ⛔ 2026-10-18 真机（§23.54）：DSH 自己的 `@deepseek-ai/dsh-atomic-write` 就是这套写法
    （其模块原话：writes a **random-suffix sibling** … then **renames it over the target**，
    并带 `WINDOWS_TRANSIENT_RENAME_ERRORS` + 20→200ms × 8 次重试），而旧版探针是**直接 write_text** ⇒
      ① 读方（DSH 热更新 / 调用方看门狗）可能读到**半截文件**（truncate 后还没写完的那一瞬）；
      ② 与 DSH 的原子替换**互相踩**：调用方实测读到过 `ENOENT`，同一时刻目录里躺着 `AGENTS.md.IPGSD`
         （那正是 DSH 的兄弟临时文件）。
    改成同一契约后，读者只会看到「旧的完整内容」或「新的完整内容」，不会再看到空/半截/缺失。
    临时名沿用 `<name>.<5 位大写>` 形态（与 DSH 一致 ⇒ 调用方「替换进行中」的判别对两边都成立）。

    `bom=True` ⇒ 以 **UTF-8 with BOM**（`utf-8-sig`）落盘；默认 `False`（行为与旧版逐字节相同）。
    ⛔ **只给 AJ 自有的 JSON**（事实 / 帧缓存 / 冻结 / 历史）开这个开关，理由是真机实测的读方缺陷：
       AJ 写出的无 BOM UTF-8 事实文件，模型用 **Windows PowerShell 5.1** 读时走
       `Get-Content <aj-facts.json> -Raw | ConvertFrom-Json` —— PS 5.1 在**不带 `-Encoding`**
       时按系统 ANSI（本机 GBK）解码，无 BOM 的 UTF-8 被解错 ⇒ ConvertFrom-Json 抛
       `Invalid object passed in, ':' or '}' expected. (N)`，**并把整份 ~23 KB 原文回显进异常信息**；
       那条 29 KB 的工具结果进上下文后驻留 148 步，折 1.41M tokens（≈该次运行 ΣcacheRead 的 10.3%）。
       实测三组对照：① 现存无 BOM 文件 `-Raw | ConvertFrom-Json` ⇒ FAIL（异常消息 23,020 字符）；
       ② 同文件加 `-Encoding UTF8` ⇒ OK, materials=13（⇒ 根因＝按 ANSI 解码，不是 JSON 坏了）；
       ③ **同样字节 + UTF-8 BOM** ⇒ PLAIN（不带 `-Encoding`）OK, materials=13 ✓。
       ⇒ 加 BOM 是唯一能修「读方带缺陷、而写方在我们手里」这一侧的最小改动。
    ⛔ **绝不给草稿 JSON 加 BOM**（`draft_content.json` / `*_content.json` 由 pyJianYingDraft /
       剪映自己写）：那些文件不归 AJ 所有，改编码可能被剪映的解析器拒收。
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + "." + "".join(random.choices(string.ascii_uppercase, k=5)))
    try:
        # utf-8-sig 写 str 时前 3 字节即 EF BB BF；bom=False 走纯 utf-8（旧行为）。
        tmp.write_text(text, encoding="utf-8-sig" if bom else "utf-8")
        last: "OSError | None" = None
        for wait in (0.0, 0.02, 0.05, 0.1, 0.2, 0.2, 0.2, 0.2):
            if wait:
                time.sleep(wait)
            try:
                os.replace(tmp, target)          # Windows 上原子；被占时抛 PermissionError
                return
            except OSError as exc:
                last = exc
        raise last if last else OSError("os.replace 失败（无异常信息）")
    finally:
        if tmp.exists():                          # 失败也**不留孤儿临时文件**
            try:
                tmp.unlink()
            except OSError:
                pass


def write_summary(path, block: str) -> "tuple[bool, str]":
    """把摘要区块写进 `AGENTS.md`：**只替换标记区块**，文件里别的内容原样保留。

    ⛔ 超 2 KB **拒绝写入并报错**（清单：硬上限 + 超限要启动断言报错）——
    宁可没有摘要，也不能让每步上下文悄悄涨 20K tokens。
    """
    size = len(block.encode("utf-8"))
    if size > SUMMARY_LIMIT_BYTES:
        return False, (f"摘要 {size} B 超过硬上限 {SUMMARY_LIMIT_BYTES} B —— 拒绝写入。"
                       f"请缩减素材条目或把细节移到 AJ_FACTS（层①）")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    old = target.read_text(encoding="utf-8-sig") if target.is_file() else ""
    if BEGIN_MARK in old and END_MARK in old:
        head = old[:old.index(BEGIN_MARK)]
        tail = old[old.index(END_MARK) + len(END_MARK):]
        new = head + block.strip("\n") + tail
    else:
        sep = "\n\n" if old.strip() else ""
        new = old.rstrip("\n") + sep + block if old.strip() else block
        if old.strip():
            new = old.rstrip("\n") + "\n\n" + block
    before = len(old.encode("utf-8"))
    atomic_write_text(target, new)                # §23.54：原子写（临时兄弟 + os.replace）
    return True, f"AGENTS.md {before} B -> {len(new.encode('utf-8'))} B（区块 {size} B / 上限 {SUMMARY_LIMIT_BYTES} B）"


def facts_for_script(res: dict) -> dict:
    """给脚本用的机器可读事实（`AJ_FACTS` / `AJ_BEATS` 的来源，走通道 B：零 token）。"""
    # ⭐ 2026-11-20 工作流重构：情况表只留结论性数字 —— 关键帧/逐帧数组/能量曲线
    #    一律不进事实（`probe()` 已经在源头就不产它们；这里只是保证旧调用方拿到的也是瘦身版）。
    out = {
        "materials": res.get("materials") or [],
        "total_seconds": res.get("total_seconds"),
        "count": res.get("count"),
        "notes": res.get("notes") or [],
    }
    # ⭐ L1 欠账：口播汇总（`speech_minutes` / `speech_material_count`）——
    #    ⛔ 没有口播 ⇒ 这两个键**一个都不写**（事实与改动前逐字节一致）。
    out.update(aj_checks.speech_totals(out["materials"]))
    # ── §5 分级器（2026-10-22）：素材侧候选档进事实（脚本里 `AJ_FACTS["grade"]` 零 token 可取）──
    # ⛔ 纯附加键：素材事实的既有字段一个都不动（指纹/气质/高光/静音段逐字段不变）。
    if res.get("grade"):
        out["grade"] = res["grade"]
    # ── §23.91②：本机已实体化的 BGM（字段名 `local_bgm`，脚本里 `AJ_FACTS["local_bgm"]`）──
    # ⛔ **一首都没有 ⇒ 不加这个键**（无缓存 BGM 的机器上，事实文件与改动前逐字节一致）。
    bgm = res.get("local_bgm") or {}
    if bgm.get("songs") or bgm.get("beats"):
        out["local_bgm"] = {
            "count": bgm.get("count", 0),
            "songs": bgm.get("songs") or [],
            "beats": bgm.get("beats") or [],
            "list": bgm.get("list"),
            "config": bgm.get("config"),
            **({"note": bgm["note"]} if bgm.get("note") else {}),
        }
    return out


def preserve_unknown_keys(new_doc: dict, facts_path="") -> dict:
    """全量重建事实前，把既有文件里 `new_doc` 没有的键**原样带回**（尤其 `sample` 样片画像）。

    ⭐ next52（2026-11-12 真机）：调用方自动的**素材探针**与模型的 `--sample-request` 并发写同一个
    `aj-facts.json`；探针走 `facts_for_script`（全量重建，只有 materials/grade/local_bgm/notes），
    会把模型刚合并进去的 `sample` 键**冲掉** ⇒ 下一轮 `spec_request_miss` 把「样片.mp4」当点名素材
    误报，白烧 8 步返工（读 aj-lib 源码 + 重跑画像 + 重写 spec）。
    ⛔ 与 `aj_rescan.recompute()`（`out = dict(facts)`）同一条纪律：只更新已知键，未知键逐键保留。
    ⛔ 读不出/顶层不是对象 ⇒ 原样返回，绝不抛（探针绝不许因为这条合并而失败）。
    """
    if not facts_path:
        return new_doc
    try:
        old = json.loads(Path(facts_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return new_doc
    if not isinstance(old, dict):
        return new_doc
    for _k, _v in old.items():
        if _k not in new_doc:
            new_doc[_k] = _v
    return new_doc


def _fmt(res: dict) -> str:
    lines = [f"[PROBE] {res['count']} 个素材 / 总时长 {res['total_seconds']}s"]
    # §5 分级器（2026-10-22）：素材侧候选档也进感知日志 —— 调用方日志里一眼能看到这轮的档位。
    _g = res.get("grade") or {}
    if _g:
        lines.append(f"[GRADE] 素材侧 {_g.get('tier_hint')} · {_g.get('clips')} 段 / "
                     f"{_g.get('seconds')}s / 一致性冲突 {_g.get('conflicts')} "
                     f"{_g.get('conflict_detail')}（最终档与读图许可由 --grade 用用户原话算）")
    for m in res["materials"]:
        if m["kind"] == "video":
            lines.append(f"  {m['name']}  {m['width']}x{m['height']}  {m['duration']/1_000_000:.2f}s  "
                         f"亮度 {m.get('brightness', '-')}  清晰度 {m.get('sharpness', '-')}")
        else:
            lines.append(f"  {m['name']}  [音频]  {m['duration']/1_000_000:.2f}s")
        beats = m.get("beats") or {}
        if beats.get("onsets"):
            lines.append(f"     节拍点(s): {beats['onsets']}")
        if beats.get("covered_s"):
            lines.append(f"     节拍覆盖：只到 {beats['covered_s']}s")
            if beats.get("covered_note"):
                lines.append(f"       {beats['covered_note']}")
        segs = beats.get("silence_segments") or []
        if segs:
            lines.append(f"     静音段(s): {segs}")
        vis = m.get("visual") or {}
        if vis:
            wins = [[w["start"], w["end"]] for w in (vis.get("highlights") or [])]
            lines.append(f"     高光窗口(s): {wins}  切点(s): {vis.get('cuts_s')}  "
                         f"曲线 {vis.get('points')} 点/step {vis.get('step_s')}s/{vis.get('ms')}ms")
        if m.get("keyframes"):
            lines.append(f"     关键帧: {m.get('keyframe_times')}"
                         f"（{'复用缓存' if m.get('keyframes_cached') else '新抽'} "
                         f"{m.get('keyframes_ms')}ms）")
    for n in res["notes"]:
        lines.append(f"  [NOTE] {n}")
    # §23.91②：本机已实体化的 BGM（CLI 与感知日志里能一眼看到，0 首就打 0）
    bgm = res.get("local_bgm") or {}
    songs = bgm.get("songs") or []
    lines.append(f"  [BGM] 本机已实体化 {len(songs)} 首 / 卡点文件 {len(bgm.get('beats') or [])} 个"
                 f"（{bgm.get('ms')}ms，名单 {bgm.get('list') or '无'}）")
    for s in songs:
        lines.append(f"      {s.get('name') or s.get('id') or '(无名单)'}  "
                     f"{s.get('duration_s')}s  {s.get('audio')}"
                     + (f"  卡点 {s['beat_taps']} 点（归属未确认）" if s.get("beat_taps") else ""))
    if bgm.get("note"):
        lines.append(f"      [NOTE] {bgm['note']}")
    return "\n".join(lines)


def frames_at_root(facts_path="") -> Path:
    """点播帧目录 = `<同一个 home>/aj-frames-at` —— ⛔ **与 `aj-frames` 分开** ✗（§23.125 P8-B）。

    理由：`aj-frames` 是**感知产物**（探针按指纹缓存 ✓ 会被"重抽前清目录"整目录换掉 ✓），
    点播帧是**规划期的临时取证** ✓ ⇒ 混在一起会让两者互相清掉 ✗（§23.90/§23.101 的老伤）。
    """
    return frames_root(facts_path).with_name(FRAMES_AT_DIR_NAME)


def parse_frames_at(spec: str) -> "list[tuple[str, list[float]]]":
    """`"a.mp4:1.5,3.0;b.mp4:2"` ⇒ `[("a.mp4", [1.5, 3.0]), ("b.mp4", [2.0])]`。

    ⛔ **只认素材名**（事实里的 `name`），⛔ 不收绝对路径 ✗ —— 路径由调用方从事实里自己取
    （与 `--sample-request` 同一个契约：模型只转述"要看哪一段"，⛔ 不自己抠路径 ✗）。
    ⚠️ 时刻范围校验（0 ≤ t）在调用处做 ✓（这里只管语法）。
    """
    out = []
    for chunk in str(spec or "").split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        if ":" not in chunk:
            raise ValueError(f"点播格式要 `素材名:时刻[,时刻…]`，这一条没有冒号：{chunk!r}")
        name, _, times_s = chunk.partition(":")
        name = name.strip()
        if not name:
            raise ValueError(f"点播格式的素材名为空：{chunk!r}")
        times = []
        for tok in times_s.replace("，", ",").split(","):
            tok = tok.strip()
            if not tok:
                continue
            times.append(float(tok))
        if not times:
            raise ValueError(f"点播格式没给时刻：{chunk!r}")
        out.append((name, times))
    if not out:
        raise ValueError("点播格式为空")
    return out


def extract_frame_at(src, t: float, out: Path) -> bool:
    """抽**指定时刻**一张到 `out`。ffmpeg 参数与 `probe_keyframes` **完全相同** ✓（同宽同质量 ✓）。

    ⛔ 产物校验照旧（返回码 + 非空 + JPEG 魔数 `FF D8 FF`）⇒ 抽失败**不认** ✓（绝不把坏文件给出）。
    """
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        ffmpeg = jianying_ffmpeg()
        proc = subprocess.run(
            [ffmpeg, "-v", "error", "-y", "-ss", f"{float(t):.2f}", "-i", str(src),
             "-frames:v", "1", "-vf", f"scale={KEYFRAME_WIDTH}:-2",
             "-q:v", str(KEYFRAME_QUALITY), str(out)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=_NO_WINDOW)
        if proc.returncode != 0 or not out.is_file() or out.stat().st_size <= 0:
            return False
        with open(out, "rb") as fh:
            return fh.read(3) == b"\xff\xd8\xff"
    except Exception:                                           # noqa: BLE001
        return False


def frames_at_main(spec: str, facts_path: str = "") -> int:
    """`--frames-at` 支路：**按需点播关键帧**（§23.125 P8-B / 收口 P6 的"按需"那一半）。

    ⛔ **纯加法**：不写事实 ✗、不写 `aj-frames` ✗、不写素材清单 ✗、不碰用户素材目录 ✗；
    ⭐ 唯一会写的是 ①`aj-frames-at/<素材名>/<秒>.jpg` ②（有冻结档时）把**新发的**并进
    `aj-grade-freeze.json` 的 `granted`（⇒ 事后稽核 `scripts\\audit-read-image.mjs` 仍然成立 ✓）。

    **预算口径与 `--grade` 完全同源** ✓：`aj_checks.READ_FRAMES`（20）是唯一出处 ✓；已发清单 =
    冻结档里的 `granted`（没有冻结档就被当成"还没发过" ✓ ⇒ 点播的这几张先占预算 ✓）。
    ⭐ next35：**没有"不许读图"许可了** —— 点播永远可用，只要还有预算余额。
    发满 ⇒ **如实说 + rc=0** ✓（⛔ 不是错误 ✗：模型该做的是用已发的收手 ✓）。
    """
    try:
        pairs = parse_frames_at(spec)
    except ValueError as exc:
        print(f"[ERROR] 点播参数不对：{exc}")
        return 2
    facts_path = facts_path or os.environ.get("AJ_FACTS", "").strip()
    mats = []
    if facts_path and Path(facts_path).is_file():
        try:
            facts = json.loads(Path(facts_path).read_text(encoding="utf-8-sig"))
            mats = [m for m in (facts.get("materials") or []) if isinstance(m, dict)]
        except Exception as exc:                                # noqa: BLE001
            print(f"[ERROR] 读不到事实 {facts_path}：{type(exc).__name__}: {exc}")
            return 2
    if not mats:
        print("[ERROR] --frames-at 需要事实（先让调用方跑一次感知，或给 `--facts X.json`）"
              "—— 素材名要到事实里定位源文件")
        return 2
    by_name = {str(m.get("name")): m for m in mats}
    freeze_path = aj_checks.grade_freeze_path(facts_path) if facts_path else ""
    frozen = aj_checks.load_freeze(freeze_path) if freeze_path else {}
    budget = int(aj_checks.READ_FRAMES)
    granted = [str(x) for x in (frozen.get("granted") or [])]
    room = max(0, budget - len(granted))
    already = set(granted)
    issued, refused, missing, had = [], [], [], []
    for name, times in pairs:
        m = by_name.get(name)
        if not m:
            missing.append(name)
            continue
        src = m.get("path")
        # 片长（事实里是**微秒** ✓）—— 只用来把"抽帧失败"说清楚（⛔ 不当判据 ✗）
        dur_s = None
        try:
            raw = float(m.get("duration") or 0)
            dur_s = raw / 1e6 if raw > 1000 else raw
        except (TypeError, ValueError):
            dur_s = None
        for t in times:
            if t < 0:
                missing.append(f"{name}@{t}")
                continue
            out = frames_at_root(facts_path) / name / f"{float(t):.2f}.jpg"
            # ⭐ 幂等：**已经发过的**（含本轮前面刚发的）⇒ 不再占预算、也不重抽 ✓
            if str(out) in already:
                had.append(f"{name}@{t:.2f}")
                continue
            if len(issued) >= room:
                refused.append(f"{name}@{t:.2f}")
                continue
            if not out.is_file() and not extract_frame_at(src, t, out):
                missing.append(f"{name}@{t:.2f}（抽帧失败"
                               + (f"，该片长 {dur_s:.2f}s —— 时刻可能已到片尾" if dur_s else "")
                               + "）")
                continue
            issued.append(str(out))
    if had:
        print(f"[FRAMES-AT] 这 {len(had)} 条**本运行已经发过**（⛔ 不再占预算、不重抽 ✓）："
              + "；".join(had[:6]))
    if missing:
        print("[FRAMES-AT] ⚠️ 这几条没发出来（素材名对不上 / 抽帧失败）：" + "；".join(missing[:8]))
    if issued:
        print(f"[FRAMES-AT] 点播发了 {len(issued)} 张（预算 {len(granted) + len(issued)}/{budget}）：")
        for p in issued:
            print(f"  {p}")
    if refused:
        print(f"[FRAMES-AT] ⛔ 预算已满（{budget}/{budget}）⇒ 这 {len(refused)} 条没发：" +
              "；".join(refused[:6]) + " ⇒ 用已发的看完就收手，⛔ 不许照命名规律猜路径、⛔ 不许列目录")
    if not issued and not refused and not had:
        print("[FRAMES-AT] 这一轮没有新发的帧")
    if issued and freeze_path and frozen:
        # ⭐ 并集写回冻结档（**新发的接在后面** ✓ 顺序稳定 ✓ 上限由 room 保证 ✓）
        union = granted + [p for p in issued if p not in set(granted)]
        ok = aj_checks.save_freeze(
            freeze_path, frozen, str(frozen.get("request") or ""),
            recorded=bool(frozen.get("recorded")),
            granted_union=union)
        print(f"[FRAMES-AT] 已把这几张并进本运行的发放清单（{len(union)}/{budget}）"
              f"{'' if ok else ' ⚠️ 冻结档写回失败（不影响这次点播）'}")
    return 0


def main(argv: "list[str]") -> int:
    """CLI。调用方怎么用（Step 3）：

        python aj_probe.py <素材目录> --agents <DSH_HOME>/AGENTS.md \
               --facts <DSH_HOME>/aj-facts.json --deps ok|degraded [--deps-reason ...]

    ⇒ 摘要进上下文（≤2 KB），事实进 `aj-facts.json`（被执行器注入脚本，零 token）。
    """
    aj_env.fix_stdio_encoding()
    args, flags, opts = [], set(), {}
    i = 1
    while i < len(argv):
        a = argv[i]
        if a in ("--agents", "--facts", "--deps", "--deps-reason", "--limit",
                 "--sample", "--sample-json", "--sample-text", "--sample-request", "--frames-at"):
            opts[a] = argv[i + 1] if i + 1 < len(argv) else ""
            i += 2
            continue
        if a.startswith("--"):
            flags.add(a)
        else:
            args.append(a)
        i += 1
    # 会话分析目录：事实缺了就先用共享事实播种（只认同一个素材夹；⛔ 不写错素材）
    _seeded = aj_env.seed_session_facts(opts.get("--facts") or os.environ.get("AJ_FACTS", ""))
    if _seeded:
        print(f"[FACTS] seeded-from-shared {_seeded}")
    # ── ⭐ §23.112 想法 2：样片画像入口（**纯加法**）────────────────────────────────
    # 用法：`python aj_probe.py --sample <成片.mp4> [--sample-json X.json] [--sample-text X.md]
    #                            [--facts <aj-facts.json>]`
    # ⛔ 这条支路**只读**：不抽帧到 aj-frames、不写素材清单、不碰既有字段与输出格式
    #    ⇒ 放在"素材参数校验"之前，且 `--sample` 的值不会混进素材清单（它在 opts 里）。
    # ⭐ §23.116：带 `--facts` 时把**精简画像**写进事实的新键 `sample`（只加这一个键）。
    if opts.get("--sample"):
        return sample_main(opts["--sample"], opts.get("--sample-json", ""),
                           opts.get("--sample-text", ""), opts.get("--facts", ""),
                           uniform="--sample-uniform" in flags)
    # ── ⭐ §23.116 第 2 轮：`--sample-request "<用户原话>"`（调用方自己取路径 ⇒ 画像进事实）──────
    # ⛔ 与 `--sample` 同一条支路：**只读**素材（不抽帧到 aj-frames、不写素材清单、不碰用户素材目录、
    #    不拿探针锁）；唯一会写的是事实文件的新键 `sample`（`write_sample_into_facts` 逐键保留既有键）。
    # ⭐ 与 `aj_rescan.py --grade` 同一个契约：模型只把**用户原话原样**交过来。
    if "--sample-request" in opts:
        text = opts["--sample-request"]
        if not text:
            print("[ERROR] --sample-request 后面要跟**用户原话**（原样转述，⛔ 不要自己改写、"
                  "⛔ 不要自己先把路径抠出来）")
            return 2
        return sample_request_main(
            text, opts.get("--facts", "") or os.environ.get("AJ_FACTS", "").strip())
    # ── ⭐ §23.125（P8-B）：`--frames-at "<素材名>:<时刻[,时刻…]>[;…]"` **按需点播**关键帧 ────
    #    与 `--sample`/`--sample-request` 同一模式：**纯加法支路**，放在"素材参数校验"之前 ✓
    #    （所以素材夹位置不会混进 `args` ✓）。⛔ 不写事实、⛔ 不写 `aj-frames`（写 `aj-frames-at/` ✓）。
    if "--frames-at" in opts:
        spec = opts["--frames-at"]
        if not spec:
            print("[ERROR] --frames-at 后面要跟 `素材名:时刻[,时刻…]`（多条用 `;` 隔开）—— "
                  "素材名照事实里的 `name`，⛔ 不要给路径")
            return 2
        return frames_at_main(spec, opts.get("--facts", ""))
    if not args:
        print("用法：python aj_probe.py <素材目录或文件> [--agents X.md] [--facts X.json] "
              "[--deps ok|degraded] [--deps-reason ...] [--no-frames] [--no-beats] "
              "[--keyframes] [--json]\n"
              "      python aj_probe.py --sample <成片.mp4> [--sample-json X.json] "
              "[--sample-text X.md] [--facts <aj-facts.json>] [--sample-uniform]"
              "  # 样片手法画像（想法 2：只读、不生成；带 --facts ⇒ 精简画像进事实新键 sample；"
              "--sample-uniform ⇒ 关掉自适应细看、整段 10fps 老口径）\n"
              "      python aj_probe.py --sample-request \"<用户原话>\" [--facts X.json]"
              "  # §23.116：调用方**自己**从原话里取样片路径 ⇒ 画像进事实 + 打印同款要求"
              "（⛔ 别自己抠路径；没点名样片 = 正常，rc=0）\n"
              "      python aj_probe.py --frames-at \"<素材名>:<时刻[,时刻…]>[;…]\" [--facts X.json]"
              "  # §23.125：**按需点播**关键帧（抽到 `<home>/aj-frames-at/`，与 aj-frames 分开；"
              "仍受本轮读图预算约束（素材 ≤20；样片开场帧另 ≤12），发满就如实说、rc=0）")
        return 2
    targets = collect(args)
    if not targets:
        print("[ERROR] 没找到可探测的素材（目录只取一层，不递归）")
        return 1
    # §23.101：同一个素材夹同一时刻**只允许一个探针**（两个探针会互相清掉对方刚写的帧 ⇒ 事实里一片死链）。
    # 锁按**命令行给的素材夹/文件**（resolve 后）算，⛔ 不按抽出来的素材清单 —— 素材增减不该换锁。
    lock, why = acquire_probe_lock(args, opts.get("--facts", ""))
    if lock is None:
        print(f"[PROBE] 跳过：同一个素材夹已有探针在跑（{why}）"
              f"⇒ 本轮不抽帧、不写事实（⛔ 两个探针同时抽会互相清掉对方刚写的帧）；"
              f"要看最新事实就等它跑完再跑一次")
        return 0
    try:
        try:
            # ⭐ 2026-11-20：关键帧改为**按需**（`--keyframes` 才抽）；默认不再进情况表。
            res = probe(targets, with_frames="--no-frames" not in flags,
                        with_beats="--no-beats" not in flags,
                        with_keyframes="--keyframes" in flags,
                        facts_path=opts.get("--facts", ""))
        except ProbeUnavailable as exc:
            print(f"[ERROR] {exc}")
            return 2

        rc = 0
        if "--json" in flags:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(_fmt(res))

        if opts.get("--facts"):
            facts_path = Path(opts["--facts"])
            facts_path.parent.mkdir(parents=True, exist_ok=True)
            facts_doc = preserve_unknown_keys(facts_for_script(res), opts["--facts"])
            # ⭐ 事实自报素材夹（2026-11-03 §23.204）：调用方据此判断"事实属于哪个夹子"，
            #    `aj_rescan --in` 切过夹子之后不会再拿旧工作区覆盖它。
            if args and Path(args[0]).is_dir():
                facts_doc["materials_dir"] = str(Path(args[0]).resolve())
            atomic_write_text(facts_path, json.dumps(facts_doc, ensure_ascii=False, indent=1))
            # ⛔ 事实**不写 BOM**（2026-11-27 真机：BOM 让模型脚本 json.load(utf-8) 必炸）
            print(f"[FACTS] {facts_path} （{facts_path.stat().st_size} B）—— 执行器会注入成 AJ_FACTS/AJ_BEATS"
                  f"；关键帧根 = {frames_root(opts.get('--facts', ''))}（与事实**同一个 home**）")
        if opts.get("--agents"):
            block = render_summary(res, materials_dir=str(Path(args[0]).resolve()) if Path(args[0]).is_dir() else "",
                                   deps=opts.get("--deps", "ok"), deps_reason=opts.get("--deps-reason", ""))
            ok, msg = write_summary(opts["--agents"], block)
            print(f"[SUMMARY] {'OK' if ok else 'ERROR'} {msg}")
            if not ok:
                rc = 3
        return rc
    finally:
        release_probe_lock(lock)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
