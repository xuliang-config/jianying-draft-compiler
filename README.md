# jianying-draft-compiler

用自然语言驱动剪映专业版自动剪辑的 Agent Skill：扫描素材得到事实表 → 写创作稿与施工图 → 确定性编译器生成剪映草稿并做六项结构校验。

它不是「一键成片」工具：模型负责创作决定（选择什么素材、什么节奏、什么手法），执行器负责把这些决定**确定性地**编译成草稿。模型不写 Python，只写两份文件——人读的 `aj-proposal.md` 与机器读的 `aj-spec.json`。

## 环境要求

| 项 | 要求 |
|---|---|
| 系统 | Windows 10/11（执行器目前只支持 Windows） |
| 剪映 | 已安装剪映专业版（需要它的 `ffmpeg.exe` 与草稿目录） |
| Python | 3.9+，`pip install pyJianYingDraft==0.3.0 numpy pillow` |

## 安装

把整个目录放进你的 Agent 的 skills 目录（例如 Claude Code 的 `~/.claude/skills/`、Qoder 的 `~/.qoder/skills/`），确保目录名与 `SKILL.md` 里的 `name` 一致：

```
~/.claude/skills/jianying-draft-compiler/
├── SKILL.md
├── scripts/        # 执行器（编译器 / 素材探针 / 校验）
└── references/     # spec 规范、枚举速查、分模块指南
```

## 快速开始

在素材所在工作区里：

```powershell
# 1) 扫描素材，建事实表
python scripts/aj_rescan.py "<素材夹>" --facts .aj\aj-facts.json
python scripts/aj_rescan.py --materials --facts .aj\aj-facts.json

# 2) 按 references/spec-template.md 写 aj-proposal.md 与 aj-spec.json

# 3) 干跑：只校验 + 编译到内存
$env:AJ_FACTS = "$PWD\.aj\aj-facts.json"
python scripts/aj_run.py --build --dry

# 4) 正式编译：落盘到剪映草稿目录 + 六项结构校验
python scripts/aj_run.py --build
```

退出码：`0` 成功 / `1` spec 或结构不合规 / `2` 执行器自身错误。正式编译后输出 `[AJ] check name=… status=ok|FAIL` 六行，全 ok 才算完成；`[AJ] draft name=… folder=…` 给出草稿名与位置。

草稿目录默认读剪映自己的设置；要指定别处可设 `AJ_DRAFT_ROOT`。

## 能做什么

通过 spec 字段可控制：多轨图层、裁切、色度抠图、混合模式、画布背景填充、美颜（`figure`）、滤镜与强度、转场、蒙版、关键帧、文字（字体/花字/气泡/边框/背景/阴影）、贴纸、字幕（直接导入 SRT）、BGM 淡入淡出与场景音/音色/声音成曲、变速、踩点对齐。

完整字段与值域见 `references/spec-template.md`，真实枚举名见 `references/enums-quickref.md`，各能力的使用纪律见 `references/` 下对应文档。

## 交付物与限制

- 产出是**剪映草稿**，不是导出视频；最终渲染在剪映里完成。
- 只支持 Windows + 剪映专业版；依赖 `pyJianYingDraft==0.3.0`。
- 口播识别/按说话剪需要自备 ASR 服务（设 `AJ_ASR_URL`，见 `references/speech.md`）；未配置时该能力自动跳过。
- 素材数字（时长、宽高、亮度、节拍、高光）只来自事实表，不猜测；spec 里的枚举名必须真实存在，`schema` 检查会报错并给出最接近的真名。

## 第三方依赖

`pyJianYingDraft`、`numpy`、`pillow` 通过 pip 安装，各自遵循其自身许可证。剪映专业版为字节跳动产品，本项目不包含其任何文件。

## License

MIT，见 [LICENSE](LICENSE)。