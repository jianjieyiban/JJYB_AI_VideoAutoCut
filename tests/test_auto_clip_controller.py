import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

import backend.engine.puppet_sync_engine as puppet_sync_module
from backend.engine.auto_clip_controller import AutoClipController
from backend.engine.puppet_sync_engine import PuppetSyncEngine


def _ffmpeg() -> str:
    exe = shutil.which('ffmpeg')
    if not exe:
        pytest.skip('需要 ffmpeg 在 PATH 中')
    return exe


@pytest.fixture(scope='module')
def real_video(tmp_path_factory):
    """1 秒 320x240@30fps 真实测试视频（规范化环节需要真实媒体文件）。"""
    path = tmp_path_factory.mktemp('media') / 'clip.mp4'
    subprocess.run(
        [_ffmpeg(), '-hide_banner', '-loglevel', 'error',
         '-f', 'lavfi', '-i', 'testsrc=duration=1:size=320x240:rate=30',
         '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-y', str(path)],
        check=True)
    return str(path)


@pytest.fixture(scope='module')
def real_audio(tmp_path_factory):
    """1 秒 48kHz 立体声静音 MP3（ffprobe 时长探测需要真实音频）。"""
    path = tmp_path_factory.mktemp('media') / 'silence.mp3'
    subprocess.run(
        [_ffmpeg(), '-hide_banner', '-loglevel', 'error',
         '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo', '-t', '1',
         '-y', str(path)],
        check=True)
    return str(path)


@pytest.fixture
def controller(tmp_path):
    instance = AutoClipController.__new__(AutoClipController)
    instance.temp_dir = tmp_path
    instance.output_dir = tmp_path
    instance.config = {'tts_voice': 'test', 'subtitle_enabled': False}
    instance.tts_engine = Mock()
    instance.audio_normalizer = Mock()
    instance.audio_processor = Mock()
    instance.audio_processor.ffmpeg_path = _ffmpeg()
    instance.clipper = Mock()
    instance.composer = Mock()
    return instance


def test_tts_failure_stops_workflow_instead_of_dropping_narration(controller):
    controller.tts_engine.synthesize.return_value = False
    with pytest.raises(RuntimeError, match='音频生成失败'):
        asyncio.run(controller._step3_generate_voiceover({'narrations': [{'text': 'hello'}]}))


def test_empty_video_clips_report_failure(controller):
    with pytest.raises(ValueError, match='视频片段'):
        asyncio.run(controller._step5_compose_final_video([], [], None, 'out.mp4'))


def test_partial_clip_failure_stops_workflow(controller):
    controller.clipper.batch_clip_videos.return_value = ['one.mp4']
    script = {'narrations': [{'time_range': '0s-1s'}, {'time_range': '1s-2s'}]}
    with pytest.raises(RuntimeError, match='剪辑'):
        asyncio.run(controller._step4_clip_videos('source.mp4', script))


def test_mismatched_audio_count_reports_failure(controller, real_video, real_audio):
    """提供了配音但数量与片段不齐 → 明确报错，不静默丢弃缺段。"""
    with pytest.raises(ValueError, match='配音数量不一致'):
        asyncio.run(controller._step5_compose_final_video(
            [real_video, real_video], [{'audio_path': real_audio}], None, 'out.mp4'))


def test_missing_export_is_not_reported_as_success(controller, real_video, tmp_path):
    """合成器返回了路径但文件未落盘 → 必须报"最终视频导出失败"，不误报成功。"""
    controller.composer.merge_materials.return_value = str(tmp_path / 'out.mp4')
    with pytest.raises(RuntimeError, match='最终视频'):
        asyncio.run(controller._step5_compose_final_video([real_video], [], None, 'out.mp4'))


def test_successful_export_without_narration_does_not_use_stale_audio(
        controller, real_video, tmp_path):
    """无配音导出：不残留旧音轨（audio_path 必须为 None），正常返回输出路径。"""
    (tmp_path / 'merged_audio.mp3').write_bytes(b'old audio')

    def compose(**kwargs):
        assert kwargs['audio_path'] is None
        (tmp_path / 'out.mp4').write_bytes(b'video')
        return kwargs['output_path']

    controller.composer.merge_materials.side_effect = compose
    result = asyncio.run(controller._step5_compose_final_video([real_video], [], None, 'out.mp4'))
    assert result == str(tmp_path / 'out.mp4')


def test_later_missing_audio_is_not_silently_dropped(
        controller, real_video, real_audio, tmp_path):
    """第1段配音存在、第2段缺失 → 在第2段处明确报错，不静默跳过继续导出。"""
    first = tmp_path / 'first.mp3'
    shutil.copy(real_audio, first)
    second = tmp_path / 'missing.mp3'
    with pytest.raises(RuntimeError, match='第2段配音文件不存在'):
        asyncio.run(controller._step5_compose_final_video(
            [real_video, real_video],
            [{'audio_path': str(first)}, {'audio_path': str(second)}],
            None, 'out.mp4'))


def test_puppet_slow_down_renders_full_target_duration(real_video, tmp_path):
    engine = PuppetSyncEngine()
    item = {
        'shot_id': 'slow', 'cut_strategy': 'slow_down',
        'source_start': 0, 'source_end': 1,
        'speed_factor': 0.5, 'final_duration': 2,
    }
    output = tmp_path / 'slow.mp4'
    assert engine._render_single_clip(real_video, item, output) == str(output)
    assert abs(engine._probe_duration(output) - 2) <= engine.ENCODING_DURATION_EPSILON


@pytest.mark.parametrize('voice_paths, missing', [
    (['missing.mp3'], True),
    (['present.mp3', 'missing.mp3'], True),
    ([], False),
])
def test_puppet_missing_voice_fails_but_no_voice_stays_silent(
        real_video, tmp_path, monkeypatch, voice_paths, missing):
    monkeypatch.setattr(puppet_sync_module, 'PROJECT_ROOT', tmp_path)
    (tmp_path / 'present.mp3').write_bytes(b'audio')
    engine = PuppetSyncEngine()
    commands = []

    def fake_ffmpeg(cmd, label, **kwargs):
        commands.append(label)
        (tmp_path / 'output' / 'videos').mkdir(parents=True, exist_ok=True)
        Path(cmd[-1]).write_bytes(b'media')

    monkeypatch.setattr(engine, '_run_ffmpeg', fake_ffmpeg)
    monkeypatch.setattr(engine, '_render_single_clip', lambda source, item, output: str(source))
    monkeypatch.setattr(engine, '_apply_transition', lambda path, *args: str(path))
    monkeypatch.setattr(engine, '_probe_duration', lambda path: 1.0)
    monkeypatch.setattr(engine, '_validate_rendered_media', lambda *args, **kwargs: None)
    timeline = [{
        'shot_id': 'narration', 'cut_strategy': 'direct',
        'source_start': 0, 'source_end': 1,
        'timeline_start': 0, 'timeline_end': 1,
        'final_duration': 1, 'voice_paths': voice_paths,
    }]
    if missing:
        with pytest.raises(FileNotFoundError, match='missing.mp3'):
            engine.render_timeline(real_video, timeline, str(tmp_path / 'out.mp4'))
        assert not any('生成配音空白段' in label for label in commands)
    else:
        assert engine.render_timeline(real_video, timeline, str(tmp_path / 'out.mp4'))
        assert any('生成配音空白段' in label for label in commands)


@pytest.mark.parametrize('case', ['accepted', 'weak', 'forged', 'wrong_time', 'unverified_title',
                                  'unverified_closing', 'unverified_opening', 'forged_quote',
                                  'fact_rejected', 'repair', 'too_long', 'too_short', 'still_long', 'offline'])
def test_local_story_evidence_requires_valid_citations_and_fact_review(case):
    from backend.config.ai_config import AIRequestError
    from backend.services.commentary_service_enhanced import (
        CommentaryInputError, CommentaryScriptError, CommentaryServiceEnhanced,
    )

    quote = '车票还在抽屉里'
    text = '有人提到那张车票还在抽屉里面。'
    draft = {'opening': '', 'closing': '', 'segments': [
        {'scene_id': 2, 'start_time': 0, 'end_time': 3, 'text': text,
         'sentence_evidence_ids': [['dialogue-1']]},
    ]}
    vision = {'local_only': True, 'analysis_source': 'local_vision', 'duration': 8, 'scenes': [
        {'id': 3, 'start_time': 3, 'end_time': 8}, {'id': 2, 'start_time': 0, 'end_time': 3},
    ], 'descriptions': [{'scene_id': 2, 'description': '人物在说话'}], 'dialogue_segments': [
        {'start': 2, 'end': 4, 'text': quote},
        {'start': 2, 'end': 4, 'text': quote},
        {'start': True, 'end': 2, 'text': '布尔时间'},
        {'start': 1, 'end': float('inf'), 'text': '无限时间'},
        {'start': 2, 'end': 1, 'text': '倒序时间'},
        {'start': 1, 'end': 2, 'text': '  '},
    ]}
    config = {'local_only': True, 'strict_timeline': False, 'structure': 'direct', 'length': 'auto',
              'target_duration_seconds': 5, 'llm': 'cloud-model'}
    if case == 'weak':
        vision['dialogue_segments'] = vision['dialogue_segments'][2:]
    elif case == 'forged':
        draft['segments'][0]['sentence_evidence_ids'] = [['invented']]
    elif case == 'wrong_time':
        draft['segments'][0]['end_time'] = 2
    elif case == 'unverified_title':
        draft.update(title='车票确实在抽屉里', title_evidence_ids=[['dialogue-1']])
    elif case == 'unverified_closing':
        draft.update(closing='车票呢？', closing_evidence_ids=[['dialogue-1']])
    elif case == 'unverified_opening':
        config['structure'] = 'question'
        draft.update(opening='车票呢？', opening_evidence_ids=[['dialogue-1']])
    elif case in {'fact_rejected', 'repair'}:
        draft['segments'][0]['text'] = '那张车票现在确实还在那个抽屉里。'
    elif case in {'too_long', 'still_long'}:
        draft['segments'][0]['text'] = text * 3
    elif case == 'too_short':
        draft['segments'][0]['text'] = quote
    calls, drafts = [], []

    def writer(prompt):
        calls.append(prompt)
        if case == 'offline':
            raise AIRequestError('本机模型不可用')
        if '## 窗口证据\n' in prompt:
            return json.dumps({'events': [{'text': quote, 'evidence_ids': ['dialogue-1']}], 'non_plot_ids': []})
        if '## 全片事件\n' in prompt:
            return json.dumps({'opening': 1, 'turns': [], 'ending': 1, 'key_dialogue': [1]})
        if '## 待审覆盖批次\n' in prompt:
            return json.dumps({'covered': {'1': [1]}, 'missing': []})
        if '## 待审整稿\n' in prompt:
            return json.dumps(dict.fromkeys(('attribution', 'transition', 'viewpoint', 'structure', 'rules'), ''))
        if '待复核句子' in prompt:
            rows = json.loads(prompt.split('## 待复核句子\n', 1)[1])
            assert quote in prompt and '不证明' in prompt
            if case in {'fact_rejected', 'repair'} and rows[0]['text'] != text:
                return json.dumps({'supported': [], 'unsupported': [1]})
            # 对标题、开头或结尾故意漏判一句，必须整体拒绝。
            review_quote = '不存在的引句' if case == 'forged_quote' else quote
            return json.dumps({'supported': [{'id': 1, 'evidence_id': 'dialogue-1', 'quote': review_quote}],
                               'unsupported': []})
        drafts.append(prompt)
        if len(drafts) == 2 and case in {'too_long', 'too_short', 'still_long'}:
            action = '扩写' if case == 'too_short' else '压缩'
            assert f'字数专项修订：{action}' in prompt
            assert 'opening + segments[].text + closing' in prompt
            previous = json.loads(prompt.split('## 字数不合格的上一稿（仅数据）\n', 1)[1])
            assert previous == draft
        if case in {'repair', 'too_long', 'too_short'} and len(drafts) == 2:
            draft['segments'][0]['text'] = text
        return json.dumps(draft)

    service = CommentaryServiceEnhanced.__new__(CommentaryServiceEnhanced)
    service.global_state = Mock()
    service._local_story_writer = Mock(return_value=writer)
    if case == 'weak':
        with pytest.raises(CommentaryInputError, match='证据'):
            service._generate_script(vision, config, 'task')
        assert not calls
    elif case == 'offline':
        with pytest.raises(AIRequestError, match='本机模型不可用'):
            service._generate_script(vision, config, 'task')
    elif case in {'accepted', 'repair', 'too_long', 'too_short'}:
        result = service._generate_script(vision, config, 'task')
        assert result['segments'][0]['text'] == text
        assert result['metadata']['source'] == 'local_llm'
        assert len(calls) == {'accepted': 6, 'repair': 8, 'too_long': 7, 'too_short': 7}[case]
        assert calls[0].count(quote) == 1
        assert all(bad not in calls[0] for bad in ('人物在说话', '布尔时间', '无限时间', '倒序时间'))
    elif case == 'still_long':
        with pytest.raises(CommentaryScriptError, match='成稿为 42 字'):
            service._generate_script(vision, config, 'task')
        assert len(calls) == 4
    else:
        with pytest.raises(CommentaryScriptError, match='证据'):
            service._generate_script(vision, config, 'task')
        if case in {'forged', 'wrong_time'}:
            assert len(drafts) == 2 and all('待复核句子' not in prompt for prompt in calls)
        if case == 'fact_rejected':
            assert len(calls) == 6
    service.global_state.create_script_generator.assert_not_called()


@pytest.mark.parametrize('case', ['accepted', 'missing_turn', 'missing_ending', 'speaker',
                                  'transition', 'rules', 'repair', 'invalid_audit', 'forged_coverage',
                                  'dropped_source', 'budget', 'cloud_accepted', 'cloud_scene_repair',
                                  'cloud_missing_ending', 'cloud_missing_existing', 'cloud_failed_repair'])
def test_whole_episode_needs_source_coverage_and_rule_review(monkeypatch, case):
    from backend.services.commentary_service_enhanced import CommentaryScriptError, CommentaryServiceEnhanced

    monkeypatch.setenv('JJYB_LOCAL_STORY_CONTEXT_BYTES', '5600')
    quotes = ['她在柜台留下车票', '票上出现陌生地址', '有人说车票属于守门人', '她把车票还给守门人']
    vision = {'local_only': True, 'analysis_source': 'local_vision', 'duration': 100,
              'scenes': [{'id': n, 'start_time': (n - 1) * 25, 'end_time': n * 25} for n in range(1, 5)],
              'descriptions': [{'scene_id': n, 'description': quotes[n - 1] + ('。' + '背景' * 80 if n == 3 else '')}
                               for n in (1, 2, 4)],
              'dialogue_segments': [{'start': 52, 'end': 53, 'text': quotes[2],
                                     'speaker_cluster': 'speaker_2', 'speaker': '未经验证的名字'},
                                    {'start': 57, 'end': 58, 'text': '请给我留门',
                                     'speaker_cluster': 'speaker_1', 'verified_speaker': '守门人'}]}
    cloud = case.startswith('cloud_')
    case = case.removeprefix('cloud_')
    if cloud:
        vision.pop('local_only')
        vision['cloud_vision'] = {'available': True}
        vision['original_scenes'] = vision['scenes']
        vision['scenes'] = vision['scenes'][:1]
    # Force more than one evidence window without expanding the must-tell evidence.
    vision['descriptions'] += [{'scene_id': 3, 'description': '背景' * (340 if cloud else 270) + str(n)}
                               for n in range(4)]
    source = ['visual-1', 'visual-2', 'dialogue-1', 'visual-7']
    draft_rows = [{'scene_id': n, 'start_time': (n - 1) * 25, 'end_time': n * 25,
                   'text': quote + '。', 'sentence_evidence_ids': [[key]]}
                  for n, (quote, key) in enumerate(zip(quotes, source), 1)]
    if case == 'missing_turn':
        del draft_rows[1]
    elif case in {'missing_ending', 'forged_coverage'}:
        draft_rows.pop()
    if cloud and case == 'accepted':
        # The model supplies narration and citations; source shots own the times.
        draft_rows.reverse()
        for row in draft_rows:
            row.pop('start_time')
            row.pop('end_time')
    if case == 'scene_repair':
        draft_rows[1]['sentence_evidence_ids'] = [[source[0]]]
    elif case == 'missing_existing':
        draft_rows[1]['text'] = '票上有字。'
    elif case == 'failed_repair':
        draft_rows.pop()
    windows, drafts, sentence_checks, whole_checks, repairs, coverage_checks = [], [], [], [], [], []

    def writer(prompt):
        if '## 单镜头返修\n' in prompt:
            data = json.loads(prompt.split('## 单镜头返修\n', 1)[1])
            repairs.append(data)
            target = 2 if case in {'scene_repair', 'missing_existing'} else 4
            assert int(data['scene_id']) == target
            assert [entry['id'] for entry in data['evidence']] == [source[target - 1]]
            assert data['text'] == {'scene_repair': quotes[1] + '。', 'missing_existing': '票上有字。'}.get(case, '')
            assert [point['id'] for point in data['required_points']] == ([] if case == 'scene_repair' else [target])
            citation = source[0] if case == 'failed_repair' else source[target - 1]
            return json.dumps({'text': quotes[target - 1] + '。', 'sentence_evidence_ids': [[citation]]})
        if '## 窗口证据\n' in prompt:
            rows = json.loads(prompt.split('## 窗口证据\n', 1)[1])
            entries = [entry for row in rows for entry in row['evidence']]
            windows.append(entries)
            if case == 'dropped_source':
                entries = [entry for entry in entries if entry['id'] != source[0]]
            return json.dumps({'events': [{'text': quotes[source.index(entry['id'])],
                                            'evidence_ids': [entry['id']]} for entry in entries if entry['id'] in source],
                               'non_plot_ids': [entry['id'] for entry in entries if entry['id'] not in source]})
        if '## 全片事件\n' in prompt:
            rows = json.loads(prompt.split('## 全片事件\n', 1)[1])
            assert {row['evidence_ids'][0] for row in rows} == set(source)
            return json.dumps({'opening': 1, 'turns': [2], 'ending': 4, 'key_dialogue': [3]})
        if '## 待复核句子\n' in prompt:
            sentence_checks.append(prompt)
            rows = json.loads(prompt.split('## 待复核句子\n', 1)[1])
            return json.dumps({'supported': [{'id': row['id'], 'evidence_id': row['evidence'][0]['id'],
                                              'quote': row['evidence'][0]['text']} for row in rows], 'unsupported': []})
        if '## 待审覆盖批次\n' in prompt:
            coverage_checks.append(prompt)
            data = json.loads(prompt.split('## 待审覆盖批次\n', 1)[1])
            covered, missing = {}, []
            for row in data['must_tell']:
                ids = [sentence['id'] for sentence in data['sentences']
                       if set(sentence['evidence_ids']).intersection(row['evidence_ids'])
                       and sentence['text'] != '票上有字。']
                if ids:
                    covered[str(row['id'])] = ids
                else:
                    missing.append(row['id'])
            if case == 'forged_coverage':
                missing.remove(4)
                covered['4'] = [1]
            return json.dumps({'covered': covered, 'missing': missing})
        if '## 待审整稿\n' in prompt:
            whole_checks.append(prompt)
            assert '禁用“然而”' in prompt and '第三人称' in prompt and '不得根据原片跨度' in prompt
            if case == 'invalid_audit':
                return '{}'
            checks = dict.fromkeys(('attribution', 'transition', 'viewpoint', 'structure', 'rules'), '')
            if case in {'speaker', 'transition', 'rules'} or (case == 'repair' and len(whole_checks) == 1):
                key = 'attribution' if case == 'speaker' else 'transition' if case == 'transition' else 'rules'
                checks[key] = '此项不符合要求'
            return json.dumps(checks)
        drafts.append(prompt)
        return json.dumps({'opening': '', 'closing': '', 'segments': draft_rows})

    service = CommentaryServiceEnhanced.__new__(CommentaryServiceEnhanced)
    service.global_state = Mock()
    service._local_story_writer = Mock(return_value=writer)
    config = {'local_only': not cloud, 'structure': 'direct', 'length': 'auto', 'narrative_view': 'third',
              'target_duration_seconds': 9 if case != 'budget' else 0.2, 'custom_prompt': '禁用“然而”'}
    if cloud:
        config['llm'] = 'selected-api'
        service._local_story_writer = Mock(side_effect=AssertionError('本机文案模型不可调用'))
        service.global_state.create_script_generator.return_value._call_provider.side_effect = (
            lambda prompt, *, strict_output: writer(prompt))
    if case in {'accepted', 'repair', 'scene_repair'} or (cloud and case in {'missing_ending', 'missing_existing'}):
        result = service._generate_script(vision, config, 'task')
        assert [row['text'] for row in result['segments']] == [quote + '。' for quote in quotes]
        assert [row['sentence_evidence_ids'] for row in result['segments']] == [[[key]] for key in source]
        assert result['segments'][-1]['end_time'] == 100
        assert result['estimated_duration_seconds'] == round(sum(map(len, quotes)) / 3.5, 2)
        assert result['metadata']['source'] == ('cloud_llm' if cloud else 'local_llm')
    else:
        message = {'budget': '预算', 'dropped_source': '窗口证据'}.get(case, '整稿')
        with pytest.raises(CommentaryScriptError, match=message):
            service._generate_script(vision, config, 'task')
    if cloud:
        service.global_state.create_script_generator.assert_called_once_with('selected-api')
        service._local_story_writer.assert_not_called()
    else:
        service.global_state.create_script_generator.assert_not_called()
    if case == 'dropped_source':
        assert len(windows) > 1 and not drafts
        assert [entry['id'] for entry in windows[-1]] == [source[0]]
        return
    assert len(windows) > 1
    assert sorted(entry['id'] for window in windows for entry in window) == sorted(
        ['dialogue-1', 'dialogue-2'] + [f'visual-{n}' for n in range(1, 8)])
    by_id = {entry['id']: entry for window in windows for entry in window}
    assert by_id['dialogue-1']['speaker_cluster'] == 'speaker_2'
    assert 'verified_speaker' not in by_id['dialogue-1']
    assert by_id['dialogue-2']['verified_speaker'] == '守门人'
    assert all('未经验证的名字' not in str(window) for window in windows)
    if case == 'budget':
        assert not drafts
    elif cloud and case in {'missing_ending', 'missing_existing', 'failed_repair'}:
        assert len(drafts) == len(repairs) == 1
        expected = 1 if case == 'failed_repair' else 2
        assert len(sentence_checks) == len(whole_checks) == len(coverage_checks) == expected
    elif case in {'invalid_audit', 'forged_coverage'}:
        assert len(drafts) == len(sentence_checks) == 1 and not repairs
        assert len(coverage_checks) == (2 if case == 'forged_coverage' else 1)
    else:
        expected = 1 if case in {'accepted', 'scene_repair'} else 2
        assert len(drafts) == len(sentence_checks) == len(whole_checks) == expected


def test_coverage_review_retries_only_incomplete_batch():
    from backend.engine.script_generator import ScriptGenerator

    points = [{'id': n, 'text': f'事件{n}', 'evidence_ids': [f'visual-{n}']} for n in range(1, 27)]
    sentences = [{'id': n, 'section': 'segment', 'text': f'事件{n}。',
                  'evidence': [{'id': f'visual-{n}'}]} for n in range(1, 27)]
    batches = []

    def writer(prompt):
        assert len(prompt.encode('utf-8')) <= 6000
        if '## 待审整稿\n' in prompt:
            assert len(json.loads(prompt.split('## 待审整稿\n')[1])) == 26
            return json.dumps(dict.fromkeys(('attribution', 'transition', 'viewpoint', 'structure', 'rules'), ''))
        data = json.loads(prompt.split('## 待审覆盖批次\n')[1])
        ids = [point['id'] for point in data['must_tell']]
        batches.append(ids)
        if len(batches) == 2:
            ids = ids[:-1]
        return json.dumps({'covered': {str(key): [key] for key in ids}, 'missing': []})

    assert ScriptGenerator.review_local_whole_story(writer, sentences, points, '', request_bytes=6000) == ([], [])
    assert batches[1] == batches[2]
    assert batches[0] + batches[1] + batches[3] == list(range(1, 27))


@pytest.mark.parametrize('problem, message', [('gap', '时间轴不连续'), ('outside', '对白无法对应'),
                                              ('missing', '缺少原片对白')])
def test_cloud_episode_rejects_incomplete_timeline_before_request(problem, message):
    from backend.services.commentary_service_enhanced import CommentaryInputError, CommentaryServiceEnhanced

    service = CommentaryServiceEnhanced.__new__(CommentaryServiceEnhanced)
    service.global_state = Mock()
    vision = {'cloud_vision': {'available': True}, 'duration': 20,
              'scenes': [{'id': 1, 'start_time': 0, 'end_time': 10},
                         {'id': 2, 'start_time': 11 if problem == 'gap' else 10, 'end_time': 20}],
              'dialogue_segments': [{'start': 19, 'end': 21, 'text': '越界对白'}]}
    if problem == 'missing':
        vision.pop('dialogue_segments')
    with pytest.raises(CommentaryInputError, match=message):
        service._generate_script(vision, {'target_duration_seconds': 8}, 'task')
    service.global_state.create_script_generator.return_value._call_provider.assert_not_called()


@pytest.mark.parametrize('mode', ['marker_only', 'missing_marker', 'wrong_source', 'forced_by_env'])
def test_local_story_does_not_route_unmarked_or_local_analysis_to_cloud(mode, monkeypatch):
    from backend.services.commentary_service_enhanced import CommentaryInputError, CommentaryServiceEnhanced

    service = CommentaryServiceEnhanced.__new__(CommentaryServiceEnhanced)
    service.global_state = Mock()
    service._local_story_writer = Mock()
    vision = {'local_only': True, 'analysis_source': 'local_vision', 'duration': 4}
    config = {}
    if mode == 'missing_marker':
        config['local_only'] = True
        vision.pop('local_only')
    elif mode == 'wrong_source':
        vision['analysis_source'] = 'cloud'
    elif mode == 'forced_by_env':
        monkeypatch.setenv('JJYB_COMMENTARY_LOCAL_ONLY', '1')
        vision.pop('local_only')
    match = '证据' if mode == 'marker_only' else '来源'
    with pytest.raises(CommentaryInputError, match=match):
        service._generate_script(vision, config, 'task')
    service.global_state.create_script_generator.assert_not_called()
    service._local_story_writer.assert_not_called()