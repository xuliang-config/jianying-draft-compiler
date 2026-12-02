"""结构化输出。⚠️ **ASCII 前缀** —— 与 SKILL.md 的「输出禁 emoji」规则一致。

理由不是"一定会崩"，而是**编码无关性**：工具端按 UTF-8 读、真人控制台按 GBK 写，
只有 ASCII 前缀在两边都一定读得对。已实测：emoji 有风险，中文与全角标点安全。

输出契约（模型与调用方都按这个读）：
    [AJ] draft name=<草稿名> folder=<草稿目录>
    [AJ] check name=<校验名> status=ok|FAIL detail=<详情>
    [AJ] warn value=<降级原因>          ← 降级信号：不是「没通过」，而是「没能判定」
                                          （由 line() 发出，例：draft-folder-unresolved / facts-unreadable）
    [AJ] result value=ok
    [AJ] result value=fail reason=<原因> ...
"""

# 退出码：0 全部通过 / 1 校验失败（草稿已生成但不合规）/ 2 runner 自身错误
import sys

# 别在随包目录里留 __pycache__（verify-aj-lib.mjs 只许 6 个 .py）
sys.dont_write_bytecode = True


EXIT_OK, EXIT_CHECK_FAILED, EXIT_RUNNER_ERROR = 0, 1, 2


def line(kind: str, **kv) -> None:
    print("[AJ] " + kind + (" " + " ".join(f"{k}={v}" for k, v in kv.items()) if kv else ""))


def ok(**kv) -> None:
    line("result", value="ok", **kv)


def fail(reason: str, **kv) -> None:
    line("result", value="fail", reason=reason, **kv)


def check(name: str, passed: bool, detail: str = "") -> None:
    line("check", name=name, status=("ok" if passed else "FAIL"), detail=detail)


def draft(name: str, folder: str) -> None:
    line("draft", name=name, folder=folder)