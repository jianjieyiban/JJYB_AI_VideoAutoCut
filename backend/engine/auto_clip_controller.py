#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""
@Project: JJYB_AI智剪
@File   : auto_clip_controller.py
@Author : AI Assistant
@Date   : 2025-11-10
@Desc   : 自动剪辑流程控制器
          整合VideoAnalyzer、ScriptGenerator、TTSEngine、VideoClipper、VideoComposer
          实现完整的视频自动剪辑工作流
"""

import os
import json
import asyncio
import math
import subprocess
import tempfile
import uuid
from fractions import Fraction
from functools import partial
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Dict, List, Optional, Any
from pathlib import Path
from datetime import datetime
from loguru import logger

# 导入核心引擎模块
try:
    from .video_analyzer import VideoAnalyzer
    from .script_generator import ScriptGenerator
    from .video_clipper import VideoClipper
    from .video_composer import VideoComposer
    from .tts_engine import TTSEngine
    from .subtitle_generator import SubtitleGenerator
    from .audio_normalizer import AudioNormalizer
    from .audio_processor import AudioProcessor
except ImportError:
    # 兼容直接运行的情况
    import sys
    sys.path.append(os.path.dirname(os.path.abspath(__file__)))
    from video_analyzer import VideoAnalyzer
    from script_generator import ScriptGenerator
    from video_clipper import VideoClipper
    from video_composer import VideoComposer
    from tts_engine import TTSEngine
    from subtitle_generator import SubtitleGenerator
    from audio_normalizer import AudioNormalizer
    from audio_processor import AudioProcessor


_tts_notices = ContextVar('tts_notices', default=None)


@contextmanager
def capture_tts_notices():
    notices = []
    token = _tts_notices.set(notices)
    try:
        yield notices
    finally:
        _tts_notices.reset(token)


class AutoClipController:
    """
    自动剪辑流程控制器

    完整工作流程：
    1. 视频分析阶段 → frame_analysis.json
    2. 文案生成阶段 → narration_script.json
    3. 配音合成阶段 → audio_files/*.mp3
    4. 视频剪辑阶段 → video_clips/*.mp4
    5. 素材合成阶段 → final_output.mp4
    """

    def __init__(self, config: Dict[str, Any]):
        """
        初始化控制器

        Args:
            config: 配置字典
                {
                    # LLM配置
                    "llm_api_key": "sk-xxx",
                    "llm_base_url": "https://api.openai.com/v1",
                    "llm_model": "gpt-4-vision-preview",
                    "llm_temperature": 0.7,

                    # TTS配置
                    "tts_provider": "edge-tts",
                    "tts_voice": "zh-CN-XiaoxiaoNeural",
                    "tts_rate": 1.0,

                    # 视频分析配置
                    "frame_interval": 3.0,  # 帧提取间隔（秒）
                    "max_frames": 100,      # 最大帧数
                    "batch_size": 5,        # 批次大小

                    # 输出配置
                    "output_dir": "./output",
                    "temp_dir": "./temp",

                    # 合成配置
                    "voice_volume": 1.0,
                    "bgm_volume": 0.3,
                    "subtitle_enabled": True,
                    "fps": 30
                }
        """
        self.config = {
            # Executa/平台调用可能只传少量配置甚至空 config：
            # LLM 三键必须兜底存在（_step1 方括号访问），无密钥时自动走宿主 LLM
            'llm_api_key': '',
            'llm_base_url': '',
            'llm_model': '',
            **(config or {}),
        }

        # 创建工作目录
        from backend.config.paths import PROJECT_ROOT, get_project_output_dir, resolve_output_path
        requested_output = self.config.get('output_dir', '')
        self.output_dir = get_project_output_dir() if not requested_output else resolve_output_path(requested_output, create_parent=True)
        requested_temp = Path(self.config.get('temp_dir', PROJECT_ROOT / 'temp'))
        temp_root = requested_temp if requested_temp.is_absolute() else PROJECT_ROOT / requested_temp
        self.output_dir.mkdir(parents=True, exist_ok=True)
        temp_root.mkdir(parents=True, exist_ok=True)
        self.temp_dir = Path(tempfile.mkdtemp(prefix='auto_clip_', dir=str(temp_root)))

        logger.info("初始化AutoClipController...")
        logger.info(f"输出目录: {self.output_dir}")
        logger.info(f"临时目录: {self.temp_dir}")

        # 初始化核心模块
        self._init_modules()

        logger.success("✅ AutoClipController初始化完成")

    def _init_modules(self):
        """初始化核心模块"""
        try:
            # 1. 视频分析器
            self.analyzer = VideoAnalyzer(output_dir=str(self.temp_dir / 'analysis'))
            logger.info("✅ VideoAnalyzer初始化完成")

            # 2. 文案生成器：无用户密钥时注入 Anna 宿主 LLM 回调（平台内开箱即用）
            llm_api_key = self.config.get('llm_api_key')
            host_text_gen = None
            if not llm_api_key:
                try:
                    from backend.engine import anna_host_llm
                    if anna_host_llm.is_host_llm_available():
                        host_text_gen = partial(anna_host_llm.sample_text, max_tokens=6000)
                        logger.info("🤖 Anna 宿主 LLM 已注入文案生成（无用户密钥，开箱即用）")
                except Exception:
                    pass
            self.script_generator = ScriptGenerator(
                api_key=llm_api_key,
                model=self.config.get('llm_model', 'gpt-4'),
                base_url=self.config.get('llm_base_url'),
                text_generator=host_text_gen,
            )
            logger.info("✅ ScriptGenerator初始化完成")

            # 3. TTS引擎
            self.tts_engine = TTSEngine(
                default_engine=self.config.get('tts_provider', 'edge-tts')
            )
            logger.info("✅ TTSEngine初始化完成")

            # 4. 视频剪辑器
            self.clipper = VideoClipper()
            logger.info("✅ VideoClipper初始化完成")

            # 5. 视频合成器（启用智能音量）
            use_smart_volume = self.config.get('use_smart_volume', True)
            self.composer = VideoComposer(use_smart_volume=use_smart_volume)
            logger.info("✅ VideoComposer初始化完成")

            # 6. 字幕生成器
            self.subtitle_generator = SubtitleGenerator()
            logger.info("✅ SubtitleGenerator初始化完成")

            # 7. 音频规范化器
            self.audio_normalizer = AudioNormalizer()
            logger.info("✅ AudioNormalizer初始化完成")

            # 8. 音频处理器（用于拼接/合并配音音频）
            self.audio_processor = AudioProcessor()
            logger.info("✅ AudioProcessor初始化完成")
            logger.info("✅ AudioNormalizer初始化完成")

        except Exception as e:
            logger.error(f"❌ 模块初始化失败: {e}")
            raise

    async def auto_clip_workflow(
        self,
        video_path: str,
        bgm_path: Optional[str] = None,
        output_filename: Optional[str] = None,
        progress_callback: Optional[callable] = None
    ) -> str:
        """
        完整自动剪辑工作流（异步）

        Args:
            video_path: 输入视频路径
            bgm_path: 背景音乐路径（可选）
            output_filename: 输出文件名（可选）
            progress_callback: 进度回调 callback(step, total, message)

        Returns:
            最终输出视频路径
        """
        logger.info("=" * 60)
        logger.info("🎬 开始视频自动剪辑工作流")
        logger.info("=" * 60)

        total_steps = 5

        try:
            if not self.config.get("bgm_enabled", True) or self.config.get("bgm_volume", 0.3) == 0:
                bgm_path = None
            else:
                from backend.config.paths import AUDIO_DIR
                bgm_path = bgm_path or self.config.get("bgm_path")
                if bgm_path:
                    if not Path(bgm_path).is_file():
                        raise FileNotFoundError(f"BGM file not found: {bgm_path}")
                    bgm_path = str(bgm_path)
                else:
                    bundled_bgm = AUDIO_DIR / "心理学治愈配乐.MP3"
                    bgm_path = str(bundled_bgm) if bundled_bgm.is_file() else None
            # 步骤1: 视频分析
            if progress_callback:
                progress_callback(1, total_steps, "分析视频内容...")

            frame_analysis_json = await self._step1_analyze_video(video_path)

            # 步骤2: 生成文案
            if progress_callback:
                progress_callback(2, total_steps, "AI生成解说文案...")

            narration_script = await self._step2_generate_script(frame_analysis_json)

            # 步骤3: 配音合成
            if progress_callback:
                progress_callback(3, total_steps, "生成配音音频...")

            audio_files = await self._step3_generate_voiceover(narration_script)

            # 步骤4: 视频剪辑
            if progress_callback:
                progress_callback(4, total_steps, "智能剪辑视频...")

            video_clips = await self._step4_clip_videos(video_path, narration_script)

            # 步骤5: 素材合成
            if progress_callback:
                progress_callback(5, total_steps, "合成最终视频...")

            final_output = await self._step5_compose_final_video(
                video_clips,
                audio_files,
                bgm_path,
                output_filename,
                narration_script  # 传递文案用于生成字幕
            )

            logger.info("=" * 60)
            logger.success(f"🎉 自动剪辑完成！")
            logger.success(f"输出文件: {final_output}")
            logger.info("=" * 60)

            return final_output

        except Exception as e:
            logger.error(f"❌ 自动剪辑工作流失败: {e}")
            raise

    async def _step1_analyze_video(self, video_path: str) -> str:
        """步骤1: 视频分析"""
        logger.info("📊 步骤1/5: 分析视频内容")

        # 提取关键帧
        key_frames = self.analyzer.extract_key_frames(
            video_path=video_path,
            interval_seconds=self.config.get('frame_interval', 3.0),
            max_frames=self.config.get('max_frames', 100)
        )

        # AI分析
        analysis_result = self.analyzer.analyze_frames_with_llm(
            key_frames=key_frames,
            llm_api_key=self.config['llm_api_key'],
            llm_base_url=self.config['llm_base_url'],
            llm_model=self.config['llm_model'],
            batch_size=self.config.get('batch_size', 5)
        )

        # 导出结果
        json_path = self.analyzer.export_analysis_json(analysis_result)

        logger.success(f"✅ 视频分析完成: {json_path}")
        return json_path

    async def _step2_generate_script(self, frame_analysis_json: str) -> Dict:
        """步骤2: 生成文案（支持钩子类型）"""
        logger.info("✍️  步骤2/5: AI生成解说文案")

        # 读取分析结果
        with open(frame_analysis_json, 'r', encoding='utf-8') as f:
            analysis_data = json.load(f)

        # 获取配置中的钩子类型
        hook_type = self.config.get('hook_type', 'suspense')
        use_viral_prompts = self.config.get('use_viral_prompts', True)

        # 使用ScriptGenerator生成文案
        vision_analysis = self._convert_to_vision_analysis(analysis_data)

        script_result = self.script_generator.generate_script(
            vision_analysis=vision_analysis,
            hook_type=hook_type,
            use_viral_prompts=use_viral_prompts,
            custom_prompt=self.config.get('custom_prompt'),
            narration_language=self.config.get('narration_language')
        )

        # 转换为narration_script格式
        narration_script = {
            'title': script_result.get('title', '精彩视频解说'),
            'narrations': []
        }

        for segment in script_result.get('segments', []):
            narration_script['narrations'].append({
                'time_range': f"{segment['start_time']:.1f}s-{segment['end_time']:.1f}s",
                'text': segment['text'],
                'duration': segment['end_time'] - segment['start_time']
            })

        # 保存文案
        script_path = self.temp_dir / 'narration_script.json'
        with open(script_path, 'w', encoding='utf-8') as f:
            json.dump(narration_script, f, ensure_ascii=False, indent=2)

        logger.success(f"✅ 文案生成完成: {script_path}")
        return narration_script

    def _convert_to_vision_analysis(self, analysis_data: Dict) -> Dict:
        """将帧分析数据转换为ScriptGenerator需要的格式"""
        scenes = []
        descriptions = []

        for i, summary in enumerate(analysis_data.get('overall_activity_summaries', [])):
            time_range = summary.get('time_range', '00:00:00-00:00:05')
            start_str, end_str = time_range.split('-')

            # 简单的时间转换（假设格式为HH:MM:SS）
            def time_to_seconds(t_str):
                parts = t_str.strip().split(':')
                if len(parts) == 3:
                    return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
                return 0

            start_time = time_to_seconds(start_str)
            end_time = time_to_seconds(end_str)

            scenes.append({
                'id': i,
                'start_time': start_time,
                'end_time': end_time,
                'duration': end_time - start_time
            })

            descriptions.append({
                'description': summary.get('summary', '精彩内容')
            })

        return {
            'scenes': scenes,
            'descriptions': descriptions
        }

    async def _step3_generate_voiceover(self, narration_script: Dict) -> List[Dict]:
        """步骤3: 配音合成"""
        logger.info("🎙️ 步骤3/5: 生成配音音频")

        audio_dir = self.temp_dir / 'audio'
        audio_dir.mkdir(exist_ok=True)

        audio_files = []
        narrations = narration_script.get('narrations', [])
        tts_voice = self.config.get('tts_voice')
        if not tts_voice:
            try:
                from backend.core.global_state import get_global_state
                language = get_global_state().get_user_setting('language', 'tts', 'zh-CN')
                tts_voice = {
                    'en': 'en-US-JennyNeural',
                    'ja': 'ja-JP-NanamiNeural',
                    'ko': 'ko-KR-SunHiNeural',
                }.get(str(language or '').lower().split('-', 1)[0], 'zh-CN-XiaoxiaoNeural')
            except Exception:
                from backend.services.voiceover_service import VoiceoverService
                tts_voice = VoiceoverService._default_voice_id()

        for i, narration in enumerate(narrations):
            text = narration['text']
            time_range = narration.get('time_range', '')

            audio_filename = f"audio_{i:03d}.mp3"
            audio_path = audio_dir / audio_filename

            # 生成音频（使用统一TTSEngine接口）
            if not text.strip():
                raise ValueError(f"Narration segment {i + 1} has empty text and cannot be aligned with a video clip")

            logger.info(f"  生成音频 {i+1}/{len(narrations)}: {audio_filename}")
            ok = self.tts_engine.synthesize(
                text=text,
                output_path=str(audio_path),
                engine=self.config.get('tts_provider', None),
                voice=tts_voice
            )
            provider = self.config.get('tts_provider') or self.tts_engine.default_engine or 'edge-tts'
            if not ok or not audio_path.exists():
                errors = [f'{provider}: {self.tts_engine.last_error or "no audio produced"}']
                audio_path.unlink(missing_ok=True)
                audio_path.with_suffix('.timestamps.json').unlink(missing_ok=True)
                if provider != 'gtts' and 'gtts' in self.tts_engine.available_engines:
                    ok = self.tts_engine.synthesize(
                        text=text, output_path=str(audio_path), engine='gtts', voice=tts_voice
                    )
                    if ok and audio_path.is_file() and audio_path.stat().st_size > 0:
                        notices = _tts_notices.get()
                        if notices is not None:
                            notices.append(
                                f'Narration segment {i + 1}: {provider} failed; fell back to Google TTS.'
                            )
                    else:
                        errors.append(f'Google TTS: {self.tts_engine.last_error or "no audio produced"}')
                else:
                    ok = False
                if not ok or not audio_path.is_file() or audio_path.stat().st_size == 0:
                    audio_path.unlink(missing_ok=True)
                    audio_path.with_suffix('.timestamps.json').unlink(missing_ok=True)
                    raise RuntimeError(
                        f'Narration segment {i + 1}: audio generation failed ({"; ".join(errors)}). '
                        'No silent substitute was used.'
                    )

            boundaries = []
            sidecar_path = audio_path.with_suffix('.timestamps.json')
            if sidecar_path.is_file():
                try:
                    with open(sidecar_path, 'r', encoding='utf-8') as metadata_file:
                        metadata = json.load(metadata_file)
                    if metadata.get('unit') == 'seconds' and metadata.get('text') == text:
                        boundaries = metadata.get('boundaries') or []
                        if not isinstance(boundaries, list):
                            boundaries = []
                except (OSError, ValueError, TypeError, AttributeError) as exc:
                    logger.warning(f'时间戳读取失败，采用句段字幕: {exc}')

            # 仅改变响度，不缩放边界；即使采用 _norm 文件也保留原合成边界。
            # 可选：进行响度标准化，避免不同句子音量差异过大
            try:
                normalized_path = audio_dir / f"audio_{i:03d}_norm.mp3"
                if self.audio_normalizer.normalize_audio_lufs(str(audio_path), str(normalized_path)):
                    audio_path = normalized_path
            except Exception as ne:
                logger.warning(f"  ⚠️ 音频标准化失败（忽略）: {ne}")

            audio_files.append({
                'audio_path': str(audio_path),
                'time_range': time_range,
                'text': text,
                'boundaries': boundaries
            })

        logger.success(f"✅ 配音合成完成，共{len(audio_files)}个音频")
        return audio_files

    async def _step4_clip_videos(
        self,
        video_path: str,
        narration_script: Dict
    ) -> List[str]:
        """步骤4: 视频剪辑"""
        logger.info("✂️  步骤4/5: 智能剪辑视频")

        clips_dir = self.temp_dir / 'clips'
        clips_dir.mkdir(exist_ok=True)

        # 根据文案时间戳剪辑视频
        clip_list = []
        for i, narration in enumerate(narration_script.get('narrations', [])):
            time_range = narration.get('time_range', '00:00:00-00:00:05')
            start_time, end_time = time_range.split('-')

            clip_list.append({
                'start': start_time.strip(),
                'end': end_time.strip(),
                'name': f'clip_{i:03d}'
            })

        # 批量剪辑
        video_clips = self.clipper.batch_clip_videos(
            input_video=video_path,
            clip_list=clip_list,
            output_dir=str(clips_dir)
        )

        if len(video_clips) != len(clip_list):
            raise RuntimeError(f"Video clipping failed: {len(video_clips)}/{len(clip_list)} clips created")

        logger.success(f"✅ 视频剪辑完成，共{len(video_clips)}个片段")
        return video_clips

    async def _step5_compose_final_video(
        self,
        video_clips: List[str],
        audio_files: List[Dict],
        bgm_path: Optional[str],
        output_filename: Optional[str],
        narration_script: Optional[Dict] = None
    ) -> str:
        """步骤5: 合成最终视频（含字幕生成）"""
        logger.info("🎞️ 步骤5/5: 合成最终视频")

        if not video_clips:
            raise ValueError("Video clip list is empty")

        narrations = (narration_script or {}).get('narrations', [])
        # 空配音/空文案 = 纯画面导出（合法）；只有"提供了但不齐"才拒绝，
        # 避免无解说场景被数量检查误伤，也防止缺段被静默跳过。
        if audio_files and len(audio_files) != len(video_clips):
            raise ValueError("Video clips and narration audio counts do not match; cannot align segment by segment")
        if narrations and len(narrations) != len(video_clips):
            raise ValueError("Video clips and narration script counts do not match; cannot align segment by segment")

        # 1. 先规范为零起点、统一帧率的纯视频，再以实际帧数建立公共时间轴。
        target_fps = Fraction(str(self.config.get('fps', 30)))
        if target_fps <= 0:
            raise ValueError('Output frame rate must be greater than 0')
        normalized_clips = []
        clip_durations = []
        for i, clip in enumerate(video_clips):
            normalized = self.temp_dir / f'normalized_{i:03d}.mp4'
            try:
                subprocess.run(
                    [self.audio_processor.ffmpeg_path, '-hide_banner', '-loglevel', 'error',
                     '-i', str(clip), '-map', '0:v:0', '-an',
                     '-vf', f'setpts=PTS-STARTPTS,fps={target_fps}', '-r', str(target_fps),
                     '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
                     '-video_track_timescale', str(target_fps.numerator),
                     '-movie_timescale', str(target_fps.numerator), '-y', str(normalized)],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300, check=True
                )
                video_probe = subprocess.run(
                    ['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-count_frames',
                     '-show_entries', 'stream=nb_read_frames,avg_frame_rate,start_time',
                     '-of', 'json', str(normalized)],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300, check=True
                )
                stream = json.loads(video_probe.stdout)['streams'][0]
                frames = int(stream['nb_read_frames'])
                actual_fps = Fraction(stream['avg_frame_rate'])
                start_time = float(stream['start_time'])
                if frames <= 0 or actual_fps != target_fps or not math.isfinite(start_time) or abs(start_time) > 0.000001:
                    raise ValueError('Normalized video has invalid frame count, frame rate, or start time')
                duration = float(frames / actual_fps)
                if not math.isfinite(duration) or duration <= 0.1:
                    raise ValueError('Normalized video has an invalid frame duration')
            except (subprocess.SubprocessError, OSError, ValueError, KeyError, IndexError, TypeError, ZeroDivisionError) as exc:
                raise RuntimeError(f'Failed to normalize clip {i + 1} or read its frame duration: {exc}') from exc
            normalized_clips.append(str(normalized))
            clip_durations.append(duration)

        merged_video = self.temp_dir / 'merged_video.mp4'
        if len(video_clips) > 1:
            self.clipper.merge_video_clips(
                clip_paths=normalized_clips,
                output_video=str(merged_video)
            )
        else:
            merged_video = Path(normalized_clips[0])

        # 2. 合并所有配音（无配音 = 纯画面导出，跳过音轨生成，防止 concat n=0 失败）
        merged_audio = None
        subtitle_narrations = []
        if audio_files:
            merged_audio_path = self.temp_dir / 'merged_audio.wav'
            command = [self.audio_processor.ffmpeg_path, '-hide_banner', '-loglevel', 'error']
            filters = []
            elapsed = 0.0
            # 以配音列表为准逐段枚举；无文案时用空 dict 兜底。
            # 不能用 zip(clip_durations, audio_files, narrations)：narrations 为空
            # 时 zip 长度为 0，循环静默跳过 → filtergraph 无输入 → ffmpeg 失败，
            # 且"第N段配音缺失"的检查永远不会执行（缺段被静默吞掉）。
            for i, audio in enumerate(audio_files):
                duration = clip_durations[i]
                narration = narrations[i] if i < len(narrations) else {}
                audio_path = Path(audio.get('audio_path') or '')
                if not audio_path.is_file():
                    raise RuntimeError(f"Narration audio for segment {i + 1} not found: {audio_path}")
                try:
                    probe = subprocess.run(
                        ['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                         '-of', 'default=noprint_wrappers=1:nokey=1', str(audio_path)],
                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=True
                    )
                    audio_duration = float(probe.stdout.strip())
                except (subprocess.SubprocessError, OSError, ValueError) as exc:
                    raise RuntimeError(f"Cannot read duration of narration segment {i + 1}: {exc}") from exc
                if not math.isfinite(duration) or duration <= 0.1 or not math.isfinite(audio_duration) or audio_duration <= 0:
                    raise ValueError(f"Invalid duration for segment {i + 1}: video={duration}, narration={audio_duration}")
                speed = max(1.0, audio_duration / (duration - 0.1))
                if speed > 2.0:
                    raise ValueError(f"Narration segment {i + 1} is too long and would need {speed:.2f}x speed to fit; shorten the text or extend the clip")
                command.extend(['-i', str(audio_path)])
                filters.append(
                    f'[{i}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,'
                    f'atempo={speed:.9f},apad,atrim=duration={duration:.9f},asetpts=PTS-STARTPTS[a{i}]'
                )
                transformed_boundaries = []
                try:
                    for boundary in audio.get('boundaries') or []:
                        start = float(boundary['start'])
                        end = float(boundary['end'])
                        if not (math.isfinite(start) and math.isfinite(end) and
                                0 <= start < end <= audio_duration):
                            raise ValueError('Subtitle boundary exceeds narration duration or is invalid')
                        transformed_boundaries.append({
                            **boundary, 'start': elapsed + start / speed,
                            'end': elapsed + end / speed
                        })
                except (ValueError, TypeError, KeyError) as exc:
                    logger.warning(f'第{i+1}段时间戳无效，采用句段字幕: {exc}')
                    transformed_boundaries = []
                subtitle_narrations.append({
                    **narration,
                    'time_range': f'{elapsed}s-{elapsed + min(duration, audio_duration / speed)}s',
                    'boundaries': transformed_boundaries
                })
                elapsed += duration
            filters.append(''.join(f'[a{i}]' for i in range(len(audio_files))) +
                           f'concat=n={len(audio_files)}:v=0:a=1[out]')
            command.extend(['-filter_complex', ';'.join(filters), '-map', '[out]', '-c:a', 'pcm_s16le', '-y', str(merged_audio_path)])
            try:
                result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
            except (subprocess.SubprocessError, OSError) as exc:
                raise RuntimeError(f"Failed to align narration audio segment by segment: {exc}") from exc
            if result.returncode != 0 or not merged_audio_path.is_file() or merged_audio_path.stat().st_size == 0:
                raise RuntimeError(f"Failed to align narration audio segment by segment: {result.stderr}")
            merged_audio = merged_audio_path
            logger.info(f"配音对齐完成: {merged_audio}")
        else:
            logger.info("未提供配音，按纯画面导出")

        # 3. 生成字幕文件（如果启用）
        subtitle_path = None
        if self.config.get('subtitle_enabled', True) and narration_script:
            try:
                logger.info("📝 生成SRT字幕...")
                subtitle_path = self.temp_dir / 'subtitle.srt'
                self.subtitle_generator.generate_srt_from_script(
                    {**narration_script, 'narrations': subtitle_narrations},
                    str(subtitle_path)
                )
                logger.success(f"✅ 字幕生成完成: {subtitle_path}")
            except Exception as e:
                raise RuntimeError(f"Subtitle generation failed: {e}") from e

        # 4. 生成最终输出文件名
        if not output_filename:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            output_filename = f"auto_clip_{timestamp}_{uuid.uuid4().hex}.mp4"

        final_output = self.output_dir / output_filename

        # 5. 合成所有素材
        options = {
            'voice_volume': self.config.get('voice_volume', 1.0),
            'bgm_volume': self.config.get('bgm_volume', 0.3),
            'subtitle_enabled': self.config.get('subtitle_enabled', True),
            'strict_voiceover': True,
            'strict_subtitles': self.config.get('subtitle_enabled', True),
            'subtitle_font_size': self.config.get('subtitle_font_size', 40),
            'subtitle_position': self.config.get('subtitle_position', 'bottom'),
            'fps': self.config.get('fps', 30),
            'threads': 2
        }

        result = self.composer.merge_materials(
            video_path=str(merged_video),
            audio_path=str(merged_audio) if merged_audio else None,
            output_path=str(final_output),
            subtitle_path=str(subtitle_path) if subtitle_path else None,
            bgm_path=bgm_path,
            options=options
        )

        if not result or not final_output.is_file() or final_output.stat().st_size == 0:
            raise RuntimeError(f"Final video export failed: {final_output}")

        logger.success(f"✅ 最终视频合成完成: {final_output}")
        return str(final_output)

    def _convert_analysis_to_markdown(self, analysis_data: Dict) -> str:
        """将视频分析结果转换为Markdown格式"""
        markdown = "# 视频内容分析\n\n"

        for i, summary in enumerate(analysis_data.get('overall_activity_summaries', [])):
            time_range = summary.get('time_range', '')
            summary_text = summary.get('summary', '')

            markdown += f"## 片段 {i+1}\n"
            markdown += f"- 时间范围：{time_range}\n"
            markdown += f"- 片段描述：{summary_text}\n"
            markdown += "- 详细描述：\n"

            # 添加对应批次的帧观察
            batch_frames = [
                f for f in analysis_data.get('frame_observations', [])
                if f.get('batch_index') == summary.get('batch_index')
            ]

            for frame in batch_frames:
                timestamp = frame.get('timestamp', '')
                observation = frame.get('observation', '')
                markdown += f"  - {timestamp}: {observation}\n"

            markdown += "\n"

        return markdown


# 便捷使用函数
async def auto_clip_video(
    video_path: str,
    config: Dict[str, Any],
    bgm_path: Optional[str] = None,
    output_filename: Optional[str] = None,
    progress_callback: Optional[callable] = None
) -> str:
    """
    一键自动剪辑视频

    Args:
        video_path: 输入视频路径
        config: 配置字典
        bgm_path: BGM路径（可选）
        output_filename: 输出文件名（可选）
        progress_callback: 进度回调（可选）

    Returns:
        最终输出视频路径
    """
    controller = AutoClipController(config)
    return await controller.auto_clip_workflow(
        video_path=video_path,
        bgm_path=bgm_path,
        output_filename=output_filename,
        progress_callback=progress_callback
    )


if __name__ == '__main__':
    # 测试代码
    test_config = {
        'llm_api_key': 'sk-xxx',
        'llm_base_url': 'https://api.openai.com/v1',
        'llm_model': 'gpt-4-vision-preview',
        'tts_provider': 'edge-tts',
        'tts_voice': 'zh-CN-XiaoxiaoNeural',
        'output_dir': './output',
        'temp_dir': './temp'
    }

    test_video = "test_video.mp4"

    if os.path.exists(test_video):
        def progress(step, total, message):
            print(f"[{step}/{total}] {message}")

        result = asyncio.run(
            auto_clip_video(
                video_path=test_video,
                config=test_config,
                progress_callback=progress
            )
        )

        print(f"完成！输出文件: {result}")
    else:
        print(f"测试视频不存在: {test_video}")
