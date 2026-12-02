# pyJianYingDraft API 签名速查（⭐ 由 `scripts/gen-api-quickref.py` 从**已安装的库**内省生成 ✓）

⛔ **这份文件不许手改** ✗ —— 手写的必然与库漂移 ✓，照着错的签名写会白烧好几轮 ✓。
要更新就跑 `python scripts\gen-api-quickref.py` ✓；门禁 `verify-api-quickref.mjs` 断言它与库逐字一致 ✓。

⭐ **怎么用**：写脚本之前**先在这里查签名** ✓ —— ⛔ 不要靠「写完跑一次看它报不报错」 ✗
（2026-10-27 真机实测：那样做在 `speed=` / `change_pitch=` / `Speed` 这些地方**反复重跑约 40 轮** ✗）。

## 0. ⭐ 先看这一节：真机逐个撞过的名字 ⇒ **真实归属**

下表每一行都是 2026-10-27 那次真机**实际报错过的**名字 ✓，右边是它在本机库里**真正的样子** ✓。
⛔ 若某行写「四条规则都没命中」，才是真的不能写 ✗。

| 名字 | 真实归属 | 怎么写 |
| --- | --- | --- |
| `speed` | `VideoSegment` 的**构造参数** ✓ | ```python
speed: Optional[float] = None
``` |
| `speed` | `AudioSegment` 的**构造参数** ✓ | ```python
speed: Optional[float] = None
``` |
| `change_pitch` | `VideoSegment` 的**构造参数** ✓ | ```python
change_pitch: bool = False
``` |
| `change_pitch` | `AudioSegment` 的**构造参数** ✓ | ```python
change_pitch: bool = False
``` |
| `volume` | `VideoSegment` 的**构造参数** ✓ | ```python
volume: float = 1.0
``` |
| `volume` | `AudioSegment` 的**构造参数** ✓ | ```python
volume: float = 1.0
``` |
| `common_keyframes` | `VideoSegment` 的**实例属性** ✓ | `seg.common_keyframes` |
| `common_keyframes` | `AudioSegment` 的**实例属性** ✓ | `seg.common_keyframes` |
| `fade` | `VideoSegment` 的**实例属性** ✓ | `seg.fade` |
| `fade` | `AudioSegment` 的**实例属性** ✓ | `seg.fade` |
| `effects` | `VideoSegment` 的**实例属性** ✓ | `seg.effects` |
| `effects` | `AudioSegment` 的**实例属性** ✓ | `seg.effects` |
| `material_instance` | `VideoSegment` 的**实例属性** ✓ | `seg.material_instance` |
| `material_instance` | `AudioSegment` 的**实例属性** ✓ | `seg.material_instance` |
| `segment_id` | `VideoSegment` 的**实例属性** ✓ | `seg.segment_id` |
| `segment_id` | `AudioSegment` 的**实例属性** ✓ | `seg.segment_id` |
| `transition` | `VideoSegment` 的**实例属性** ✓ | `seg.transition` |
| `transition` | `VideoSegment` 的**实例属性** ✓ | `seg.transition` |
| `mask` | `VideoSegment` 的**实例属性** ✓ | `seg.mask` |
| `mask` | `VideoSegment` 的**实例属性** ✓ | `seg.mask` |
| `clip_settings` | `VideoSegment` 的**构造参数** ✓ | ```python
clip_settings: Optional[pyJianYingDraft.segment.ClipSettings] = None
``` |
| `clip_settings` | `TextSegment` 的**构造参数** ✓ | ```python
clip_settings: Optional[pyJianYingDraft.segment.ClipSettings] = None
``` |
| `source_timerange` | `VideoSegment` 的**构造参数** ✓ | ```python
source_timerange: Optional[pyJianYingDraft.time_util.Timerange] = None
``` |
| `source_timerange` | `AudioSegment` 的**构造参数** ✓ | ```python
source_timerange: Optional[pyJianYingDraft.time_util.Timerange] = None
``` |
| `target_timerange` | `VideoSegment` 的**构造参数** ✓ | ```python
target_timerange: pyJianYingDraft.time_util.Timerange
``` |
| `target_timerange` | `AudioSegment` 的**构造参数** ✓ | ```python
target_timerange: pyJianYingDraft.time_util.Timerange
``` |
| `material_id` | `VideoSegment` 的**实例属性** ✓ | `seg.material_id` |
| `material_id` | `AudioSegment` 的**实例属性** ✓ | `seg.material_id` |
| `Speed` | **类** ✓（从 `pyJianYingDraft.segment` 导入 ✓） | `from pyJianYingDraft.segment import Speed`  →  `Speed(speed: float)` |
| `ScriptMaterial` | **类** ✓（从 `pyJianYingDraft.script_material` 导入 ✓） | `from pyJianYingDraft.script_material import ScriptMaterial`  →  `ScriptMaterial()` |
| `add_material` | `ScriptFile` 的方法 ✓ | `.add_material(self: 'ScriptFileProtocol', material: 'Union[VideoMaterial, AudioMaterial]') -> "'ScriptFile'"` |
| `add_segment` | `ScriptFile` 的方法 ✓ | `.add_segment(self: 'ScriptFileProtocol', segment: 'Union[VideoSegment, StickerSegment, AudioSegment, TextSegment]', track: 'Optional[Union[str, TrackRef]]' = None) -> "'ScriptFile'"` |
| `append_track` | `ScriptFile` 的方法 ✓ | `.append_track(self: 'ScriptFileProtocol', track_spec: 'TrackSpec') -> 'TrackRef'` |
| `save` | `ScriptFile` 的方法 ✓ | `.save(self) -> None` |
| `create_draft` | `DraftFolder` 的方法 ✓ | `.create_draft(self, draft_name: str, width: int, height: int, fps: int = 30, *, maintrack_adsorb: bool = True, allow_replace: bool = False) -> pyJianYingDraft.script_file.ScriptFile` |
| `add_filter` | `VideoSegment` 的方法 ✓ | `.add_filter(self, filter_type: pyJianYingDraft.metadata.filter_meta.FilterType, intensity: float = 100.0) -> 'VideoSegment'` |
| `add_filter` | `ScriptFile` 的方法 ✓ | `.add_filter(self: 'ScriptFileProtocol', filter_meta: 'FilterType', t_range: 'Timerange', track_name: 'Optional[str]' = None, intensity: 'float' = 100.0) -> "'ScriptFile'"` |
| `add_effect` | `VideoSegment` 的方法 ✓ | `.add_effect(self, effect_type: Union[pyJianYingDraft.metadata.video_scene_effect.VideoSceneEffectType, pyJianYingDraft.metadata.video_character_effect.VideoCharacterEffectType], params: Optional[List[Optional[float]]] = None) -> 'VideoSegment'` |
| `add_effect` | `AudioSegment` 的方法 ✓ | `.add_effect(self, effect_type: Union[pyJianYingDraft.metadata.audio_scene_effect.AudioSceneEffectType, pyJianYingDraft.metadata.tone_effect.ToneEffectType, pyJianYingDraft.metadata.speech_to_song.SpeechToSongType], params: Optional[List[Optional[float]]] = None) -> 'AudioSegment'` |
| `add_bubble` | `TextSegment` 的方法 ✓ | `.add_bubble(self, effect_id: str, resource_id: str) -> 'TextSegment'` |
| `add_bubble` | `TextSegment` 的方法 ✓ | `.add_bubble(self, effect_id: str, resource_id: str) -> 'TextSegment'` |

## 0b. ⭐ 按**意图**查动效/转场名（⛔ 别去枚举库里翻 123 个成员 ✗）

2026-10-27 真机实测：模型要「**放大**动画」，却花 **2 轮**在库里枚举名字 ✗（`dir()` + utf8 重试 ✓）
—— ⛔ 而「放大」本来就在库里 ✓。**先用下表判断该用哪个类，再取确切成员** ✓。

| 你想做的 | 用哪一类 | 本机库里**确实有**的（按意图节选 ✓） |
| --- | --- | --- |
| 视频**入场**动画（片段开头） | `IntroType`（155 个 · 模块 `pyJianYingDraft.metadata.video_intro`） | `放大`、`旋转`、`缩小`、`弹近`、`闪屏`、`闪现`、`弹力分割`、`抖动下降`、`抖动变焦`、`抖动横移` |
| 视频**出场**动画（片段结尾） | `OutroType`（124 个 · 模块 `pyJianYingDraft.metadata.video_outro`） | `放大`、`旋转`、`缩小`、`弹远`、`闪屏`、`闪现`、`弹力分割`、`抖动变焦`、`抖动横移`、`旋转圆球` |
| 视频**组合动画**（整段持续 · 仅视频） | `GroupAnimationType`（123 个 · 模块 `pyJianYingDraft.metadata.video_group_animation`） | `弹入旋转`、`弹动冲屏`、`放大弹动`、`旋转上升`、`旋转伸缩`、`旋转回吸`、`旋转缩小`、`旋转降落`、`缩小弹动`、`缩小旋转` |
| **文字**入场动画 | `TextIntro`（145 个 · 模块 `pyJianYingDraft.metadata.text_intro`） | `放大`、`缩小`、`弹入`、`弹弓`、`弹簧`、`闪动`、`弹入跳动`、`弹性伸缩`、`抖动甩入`、`放大震动` |
| **文字**出场动画 | `TextOutro`（97 个 · 模块 `pyJianYingDraft.metadata.text_outro`） | `放大`、`缩小`、`弹出`、`弹弓`、`弹簧`、`闪动`、`弹出跳动`、`弹性伸缩`、`旋转缩放`、`旋转飞出` |
| **文字**循环动画 | `TextLoopAnim`（93 个 · 模块 `pyJianYingDraft.metadata.text_loop`） | `旋转`、`弹幕`、`闪烁`、`放大镜`、`弹幕滚动`、`抖动故障`、`放大缩小`、`弹幕_II`、`爆闪`、`声波震动` |
| **转场**（两段之间 ⇒ 在 `add_segment()` **之前**挂） | `TransitionType`（453 个 · 模块 `pyJianYingDraft.metadata.transition_meta`） | `抖动`、`拉远`、`推近`、`滑动`、`震动`、`弹出`、`弹跳`、`闪回`、`闪白`、`闪黑` |

⭐ **全量成员**见 `references/enums-quickref.md` ✓；归属由**模块路径**判定 ✓
（`video_intro`/`video_group_animation` ⇒ 视频片段用 ✓ `text_intro`/`text_loop` ⇒ 文字用 ✓
`transition_meta` ⇒ 转场 ✓）—— 这是**机器读数** ✓ ⛔ 不是猜的 ✗。

## 1. 片段类（`add_segment` 收的就是它们）

### `VideoSegment`

从 `pyJianYingDraft.video_segment` 导入：`from pyJianYingDraft.video_segment import VideoSegment`

```python
VideoSegment(self, material: Union[pyJianYingDraft.local_materials.VideoMaterial, str], target_timerange: pyJianYingDraft.time_util.Timerange, *, source_timerange: Optional[pyJianYingDraft.time_util.Timerange] = None, speed: Optional[float] = None, volume: float = 1.0, change_pitch: bool = False, clip_settings: Optional[pyJianYingDraft.segment.ClipSettings] = None)
```

可调方法：

```python
.add_animation                 (self, animation_type: Union[pyJianYingDraft.metadata.video_intro.IntroType, pyJianYingDraft.metadata.video_outro.OutroType, pyJianYingDraft.metadata.video_group_animation.GroupAnimationType], duration: Union[int, str, NoneType] = None) -> 'VideoSegment'
.add_background_filling        (self, fill_type: Literal['blur', 'color'], blur: float = 0.0625, color: str = '#00000000') -> 'VideoSegment'
.add_chroma                    (self, color: str, intensity: float = 20.0, shadow: float = 0.0, edge_smooth: float = 0.0, spill: float = 0.0) -> 'VideoSegment'
.add_effect                    (self, effect_type: Union[pyJianYingDraft.metadata.video_scene_effect.VideoSceneEffectType, pyJianYingDraft.metadata.video_character_effect.VideoCharacterEffectType], params: Optional[List[Optional[float]]] = None) -> 'VideoSegment'
.add_fade                      (self, in_duration: Union[str, int], out_duration: Union[str, int]) -> 'VideoSegment'
.add_filter                    (self, filter_type: pyJianYingDraft.metadata.filter_meta.FilterType, intensity: float = 100.0) -> 'VideoSegment'
.add_keyframe                  (self, _property: pyJianYingDraft.keyframe.KeyframeProperty, time_offset: Union[int, str], value: float) -> 'VisualSegment'
.add_mask                      (self, mask_type: pyJianYingDraft.metadata.mask_meta.MaskType, *, center_x: float = 0.0, center_y: float = 0.0, size: float = 0.5, rotation: float = 0.0, feather: float = 0.0, invert: bool = False, rect_width: Optional[float] = None, round_corner: Optional[float] = None) -> 'VideoSegment'
.add_transition                (self, transition_type: pyJianYingDraft.metadata.transition_meta.TransitionType, *, duration: Union[int, str, NoneType] = None) -> 'VideoSegment'
.set_mix_mode                  (self, mode: pyJianYingDraft.metadata.mix_mode_meta.MixModeType) -> 'VideoSegment'
```

实例属性（⭐ 造出对象后 `seg.<名字>` 直接用 ✓）：

- 构造时就能给 ✓：`change_pitch` `clip_settings` `source_timerange` `speed` `target_timerange` `volume`
- 构造后再设 ✓：`animations_instance` `background_filling` `chroma` `common_keyframes` `effects` `extra_material_refs` `fade` `filters` `mask` `material_id` `material_instance` `material_size` `mix_modes` `segment_id` `transition` `uniform_scale`

### `AudioSegment`

从 `pyJianYingDraft.audio_segment` 导入：`from pyJianYingDraft.audio_segment import AudioSegment`

```python
AudioSegment(self, material: Union[pyJianYingDraft.local_materials.AudioMaterial, str], target_timerange: pyJianYingDraft.time_util.Timerange, *, source_timerange: Optional[pyJianYingDraft.time_util.Timerange] = None, speed: Optional[float] = None, volume: float = 1.0, change_pitch: bool = False)
```

可调方法：

```python
.add_effect                    (self, effect_type: Union[pyJianYingDraft.metadata.audio_scene_effect.AudioSceneEffectType, pyJianYingDraft.metadata.tone_effect.ToneEffectType, pyJianYingDraft.metadata.speech_to_song.SpeechToSongType], params: Optional[List[Optional[float]]] = None) -> 'AudioSegment'
.add_fade                      (self, in_duration: Union[str, int], out_duration: Union[str, int]) -> 'AudioSegment'
.add_keyframe                  (self, time_offset: int, volume: float) -> 'AudioSegment'
```

实例属性（⭐ 造出对象后 `seg.<名字>` 直接用 ✓）：

- 构造时就能给 ✓：`change_pitch` `source_timerange` `speed` `target_timerange` `volume`
- 构造后再设 ✓：`common_keyframes` `effects` `extra_material_refs` `fade` `material_id` `material_instance` `segment_id`

### `TextSegment`

从 `pyJianYingDraft.text_segment` 导入：`from pyJianYingDraft.text_segment import TextSegment`

```python
TextSegment(self, text: str, timerange: pyJianYingDraft.time_util.Timerange, *, font: Optional[pyJianYingDraft.metadata.font_meta.FontType] = None, style: Optional[pyJianYingDraft.text_segment.TextStyle] = None, clip_settings: Optional[pyJianYingDraft.segment.ClipSettings] = None, border: Optional[pyJianYingDraft.text_segment.TextBorder] = None, background: Optional[pyJianYingDraft.text_segment.TextBackground] = None, shadow: Optional[pyJianYingDraft.text_segment.TextShadow] = None)
```

可调方法：

```python
.add_animation                 (self, animation_type: Union[pyJianYingDraft.metadata.text_intro.TextIntro, pyJianYingDraft.metadata.text_outro.TextOutro, pyJianYingDraft.metadata.text_loop.TextLoopAnim], duration: Union[str, float, NoneType] = None) -> 'TextSegment'
.add_bubble                    (self, effect_id: str, resource_id: str) -> 'TextSegment'
.add_effect                    (self, effect_id: str) -> 'TextSegment'
.add_keyframe                  (self, _property: pyJianYingDraft.keyframe.KeyframeProperty, time_offset: Union[int, str], value: float) -> 'VisualSegment'
.export_material               (self) -> Dict[str, Any]
```

实例属性（⭐ 造出对象后 `seg.<名字>` 直接用 ✓）：

- 构造时就能给 ✓：`background` `border` `clip_settings` `font` `shadow` `style` `text`
- 构造后再设 ✓：`animations_instance` `bubble` `change_pitch` `common_keyframes` `effect` `extra_material_refs` `material_id` `segment_id` `source_timerange` `speed` `target_timerange` `uniform_scale` `volume`

### `StickerSegment`

从 `pyJianYingDraft.video_segment` 导入：`from pyJianYingDraft.video_segment import StickerSegment`

```python
StickerSegment(self, resource_id: str, target_timerange: pyJianYingDraft.time_util.Timerange, *, clip_settings: Optional[pyJianYingDraft.segment.ClipSettings] = None)
```

可调方法：

```python
.add_keyframe                  (self, _property: pyJianYingDraft.keyframe.KeyframeProperty, time_offset: Union[int, str], value: float) -> 'VisualSegment'
.export_material               (self) -> Dict[str, Any]
```

实例属性（⭐ 造出对象后 `seg.<名字>` 直接用 ✓）：

- 构造时就能给 ✓：`clip_settings` `resource_id` `target_timerange`
- 构造后再设 ✓：`animations_instance` `change_pitch` `common_keyframes` `extra_material_refs` `material_id` `segment_id` `source_timerange` `speed` `uniform_scale` `volume`

### `FilterSegment`

从 `pyJianYingDraft.effect_segment` 导入：`from pyJianYingDraft.effect_segment import FilterSegment`

```python
FilterSegment(self, meta: pyJianYingDraft.metadata.filter_meta.FilterType, target_timerange: pyJianYingDraft.time_util.Timerange, intensity: float)
```

实例属性（⭐ 造出对象后 `seg.<名字>` 直接用 ✓）：

- 构造时就能给 ✓：`target_timerange`
- 构造后再设 ✓：`common_keyframes` `material` `material_id` `segment_id`

### `EffectSegment`

从 `pyJianYingDraft.effect_segment` 导入：`from pyJianYingDraft.effect_segment import EffectSegment`

```python
EffectSegment(self, effect_type: Union[pyJianYingDraft.metadata.video_scene_effect.VideoSceneEffectType, pyJianYingDraft.metadata.video_character_effect.VideoCharacterEffectType], target_timerange: pyJianYingDraft.time_util.Timerange, params: Optional[List[Optional[float]]] = None)
```

实例属性（⭐ 造出对象后 `seg.<名字>` 直接用 ✓）：

- 构造时就能给 ✓：`target_timerange`
- 构造后再设 ✓：`common_keyframes` `effect_inst` `material_id` `segment_id`

## 2. 素材类（构造出来再 `add_material`）

⚠️ 实测（2026-10-27 ✓）：`VideoMaterial` / `AudioMaterial` **必须给真实存在的文件** ✓
（假路径 ⇒ `FileNotFoundError` ✗）⇒ **先保证素材路径存在再构造** ✓。

### `VideoMaterial`

从 `pyJianYingDraft.local_materials` 导入：`from pyJianYingDraft.local_materials import VideoMaterial`

```python
VideoMaterial(self, path: str, material_name: Optional[str] = None, crop_settings: pyJianYingDraft.local_materials.CropSettings = <pyJianYingDraft.local_materials.CropSettings object at 0x…>)
```

实例属性（⭐ 造出对象后 `seg.<名字>` 直接用 ✓）：

- 构造时就能给 ✓：`crop_settings` `material_name` `path`
- 构造后再设 ✓：`duration` `height` `local_material_id` `material_id` `material_type` `width`

### `AudioMaterial`

从 `pyJianYingDraft.local_materials` 导入：`from pyJianYingDraft.local_materials import AudioMaterial`

```python
AudioMaterial(self, path: str, material_name: Optional[str] = None)
```

实例属性（⭐ 造出对象后 `seg.<名字>` 直接用 ✓）：

- 构造时就能给 ✓：`material_name` `path`
- 构造后再设 ✓：`duration` `material_id`

## 3. 结构类 / 常量（Timerange / TrackSpec / 文字样式…）

⚠️ **时间戳一律是微秒** ✓（`Timerange(0, 3_000_000)` = 0~3 秒 ✓ · `SEC` = 1000000 ✓）—— 真机上最容易写错的一处 ✓。

### `Timerange`

从 `pyJianYingDraft.time_util` 导入：`from pyJianYingDraft.time_util import Timerange`

```python
Timerange(self, start: int, duration: int)
```

可调方法：

```python
.export_json                   (self) -> Dict[str, int]
.import_json                   (json_obj: Dict[str, str]) -> 'Timerange'
.overlaps                      (self, other: 'Timerange') -> bool
```

实例属性（⭐ 造出对象后 `seg.<名字>` 直接用 ✓）：

- 构造时就能给 ✓：`duration` `start`

### `TrackSpec`

从 `pyJianYingDraft.track` 导入：`from pyJianYingDraft.track import TrackSpec`

```python
TrackSpec(self, track_type: pyJianYingDraft.track.TrackType, name: Optional[str] = None, mute: bool = False)
```

实例属性（⭐ 造出对象后 `seg.<名字>` 直接用 ✓）：

- 构造时就能给 ✓：`mute` `name` `track_type`

### `ClipSettings`

从 `pyJianYingDraft.segment` 导入：`from pyJianYingDraft.segment import ClipSettings`

```python
ClipSettings(self, *, alpha: float = 1.0, flip_horizontal: bool = False, flip_vertical: bool = False, rotation: float = 0.0, scale_x: float = 1.0, scale_y: float = 1.0, transform_x: float = 0.0, transform_y: float = 0.0)
```

可调方法：

```python
.export_json                   (self) -> Dict[str, Any]
```

实例属性（⭐ 造出对象后 `seg.<名字>` 直接用 ✓）：

- 构造时就能给 ✓：`alpha` `flip_vertical` `rotation` `scale_y` `transform_y`

### `CropSettings`

从 `pyJianYingDraft.local_materials` 导入：`from pyJianYingDraft.local_materials import CropSettings`

```python
CropSettings(self, *, upper_left_x: float = 0.0, upper_left_y: float = 0.0, upper_right_x: float = 1.0, upper_right_y: float = 0.0, lower_left_x: float = 0.0, lower_left_y: float = 1.0, lower_right_x: float = 1.0, lower_right_y: float = 1.0)
```

可调方法：

```python
.export_json                   (self) -> Dict[str, Any]
```

实例属性（⭐ 造出对象后 `seg.<名字>` 直接用 ✓）：

- 构造时就能给 ✓：`lower_left_x` `lower_left_y` `lower_right_x` `lower_right_y` `upper_left_x` `upper_left_y` `upper_right_x` `upper_right_y`

### `TextStyle`

从 `pyJianYingDraft.text_segment` 导入：`from pyJianYingDraft.text_segment import TextStyle`

```python
TextStyle(self, *, size: float = 8.0, bold: bool = False, italic: bool = False, underline: bool = False, color: Tuple[float, float, float] = (1.0, 1.0, 1.0), alpha: float = 1.0, align: Literal[0, 1, 2] = 0, vertical: bool = False, letter_spacing: int = 0, line_spacing: int = 0, auto_wrapping: bool = False, max_line_width: float = 0.82)
```

实例属性（⭐ 造出对象后 `seg.<名字>` 直接用 ✓）：

- 构造时就能给 ✓：`align` `alpha` `auto_wrapping` `bold` `color` `italic` `letter_spacing` `line_spacing` `max_line_width` `size` `underline` `vertical`

### `TextBorder`

从 `pyJianYingDraft.text_segment` 导入：`from pyJianYingDraft.text_segment import TextBorder`

```python
TextBorder(self, *, alpha: float = 1.0, color: Tuple[float, float, float] = (0.0, 0.0, 0.0), width: float = 40.0)
```

可调方法：

```python
.export_json                   (self) -> Dict[str, Any]
```

实例属性（⭐ 造出对象后 `seg.<名字>` 直接用 ✓）：

- 构造时就能给 ✓：`alpha` `color` `width`

### `TextBackground`

从 `pyJianYingDraft.text_segment` 导入：`from pyJianYingDraft.text_segment import TextBackground`

```python
TextBackground(self, *, color: str, style: Literal[1, 2] = 1, alpha: float = 1.0, round_radius: float = 0.0, height: float = 0.14, width: float = 0.14, horizontal_offset: float = 0.5, vertical_offset: float = 0.5)
```

可调方法：

```python
.export_json                   (self) -> Dict[str, Any]
```

实例属性（⭐ 造出对象后 `seg.<名字>` 直接用 ✓）：

- 构造时就能给 ✓：`alpha` `color` `height` `horizontal_offset` `round_radius` `style` `vertical_offset` `width`

### `TextShadow`

从 `pyJianYingDraft.text_segment` 导入：`from pyJianYingDraft.text_segment import TextShadow`

```python
TextShadow(self, *, alpha: float = 1.0, color: Tuple[float, float, float] = (0.0, 0.0, 0.0), diffuse: float = 15.0, distance: float = 5.0, angle: float = -45.0)
```

可调方法：

```python
.export_json                   (self) -> Dict[str, Any]
```

实例属性（⭐ 造出对象后 `seg.<名字>` 直接用 ✓）：

- 构造时就能给 ✓：`alpha` `angle` `color` `diffuse` `distance`

### `KeyframeProperty`

从 `pyJianYingDraft.keyframe` 导入：`from pyJianYingDraft.keyframe import KeyframeProperty`

```python
KeyframeProperty(self, *args, **kwds)
```

### `1000000` = `1000000`（常量 ✓ ⛔ 不是类 ✗）

## 4. 容器：草稿与脚本文件

### `DraftFolder`

从 `pyJianYingDraft.draft_folder` 导入：`from pyJianYingDraft.draft_folder import DraftFolder`

```python
DraftFolder(self, folder_path: str, fallback_loader: Optional[Callable[[bytes], Union[str, Dict[str, Any]]]] = None)
```

可调方法：

```python
.create_draft                  (self, draft_name: str, width: int, height: int, fps: int = 30, *, maintrack_adsorb: bool = True, allow_replace: bool = False) -> pyJianYingDraft.script_file.ScriptFile
.load_template                 (self, draft_name: str) -> pyJianYingDraft.script_file.ScriptFile
.remove                        (self, draft_name: str) -> None
```

实例属性（⭐ 造出对象后 `seg.<名字>` 直接用 ✓）：

- 构造时就能给 ✓：`fallback_loader` `folder_path`

### `ScriptFile`

从 `pyJianYingDraft.script_file` 导入：`from pyJianYingDraft.script_file import ScriptFile`

```python
ScriptFile(self, width: int, height: int, fps: int, maintrack_adsorb: bool)
```

可调方法：

```python
.add_effect                    (self: 'ScriptFileProtocol', effect: 'Union[VideoSceneEffectType, VideoCharacterEffectType]', t_range: 'Timerange', track_name: 'Optional[str]' = None, *, params: 'Optional[List[Optional[float]]]' = None) -> "'ScriptFile'"
.add_filter                    (self: 'ScriptFileProtocol', filter_meta: 'FilterType', t_range: 'Timerange', track_name: 'Optional[str]' = None, intensity: 'float' = 100.0) -> "'ScriptFile'"
.add_material                  (self: 'ScriptFileProtocol', material: 'Union[VideoMaterial, AudioMaterial]') -> "'ScriptFile'"
.add_segment                   (self: 'ScriptFileProtocol', segment: 'Union[VideoSegment, StickerSegment, AudioSegment, TextSegment]', track: 'Optional[Union[str, TrackRef]]' = None) -> "'ScriptFile'"
.append_track                  (self: 'ScriptFileProtocol', track_spec: 'TrackSpec') -> 'TrackRef'
.append_tracks                 (self: 'ScriptFileProtocol', track_specs: 'Sequence[TrackSpec]') -> 'Tuple[TrackRef, ...]'
.dump                          (self, file_path: str) -> None
.dumps                         (self) -> str
.get_imported_track            (self: 'ScriptFileProtocol', track_type: 'Literal[TrackType.video, TrackType.audio, TrackType.text]', name: 'Optional[str]' = None, index: 'Optional[int]' = None) -> 'EditableTrack'
.import_srt                    (self: 'ScriptFileProtocol', srt_path: 'str', track_name: 'str', *, time_offset: 'Union[str, float]' = 0.0, style_reference: 'Optional[TextSegment]' = None, text_style: 'TextStyle' = <pyJianYingDraft.text_segment.TextStyle object at 0x…>, clip_settings: 'Optional[ClipSettings]' = <pyJianYingDraft.segment.ClipSettings object at 0x…>) -> "'ScriptFile'"
.import_track                  (self: 'ScriptFileProtocol', source_file: "'ScriptFile'", track: 'EditableTrack', *, offset: 'Union[str, int]' = 0, new_name: 'Optional[str]' = None, under_track: 'Optional[Union[TrackRef, ImportedTrack]]' = None, over_track: 'Optional[Union[TrackRef, ImportedTrack]]' = None, at_index: 'Optional[int]' = None) -> "'ScriptFile'"
.list_imported_tracks          (self: 'ScriptFileProtocol', track_type: 'Optional[TrackType]' = None) -> 'Tuple[ImportedTrack, ...]'
.save                          (self) -> None
```

实例属性（⭐ 造出对象后 `seg.<名字>` 直接用 ✓）：

- 构造时就能给 ✓：`fps` `height` `maintrack_adsorb` `width`
- 构造后再设 ✓：`content` `duration` `imported_materials` `imported_tracks` `materials` `save_path` `tracks`

## 5. 模块级导出（共 45 个 ✓）

```python
AudioMaterial
AudioSceneEffectType
AudioSegment
ClipSettings
CropSettings
DraftFolder
EffectSegment
ExportFramerate
ExportResolution
ExtendMode
FilterSegment
FilterType
FontType
GroupAnimationType
IntroType
JianyingController
KeyframeProperty
MaskType
MixModeType
OutroType
SEC
ScriptFile
ShrinkMode
SpeechToSongType
StickerSegment
TextBackground
TextBorder
TextIntro
TextLoopAnim
TextOutro
TextSegment
TextShadow
TextStyle
Timerange
ToneEffectType
TrackRef
TrackSpec
TrackType
TransitionType
VideoCharacterEffectType
VideoMaterial
VideoSceneEffectType
VideoSegment
tim
trange
```

⚠️ **没在这张表里的类不等于不存在** ✗ —— 它可能藏在子模块里 ✓（`Speed` 就是 ✓ 见第 0 节 ✓）：
`from pyJianYingDraft.segment import Speed` ✓。找类名的办法：在库里 `grep -r "^class 名字"` ✓。

⚠️ 与枚举有关的取值（字体/特效/滤镜/转场/动画名）**不在这份文件里** ✓ ⇒ 看 `enums-quickref.md` ✓。
