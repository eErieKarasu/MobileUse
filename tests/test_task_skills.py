import json
import shutil
from pathlib import Path

import httpx
import pytest

import main
from agent.model import RemoteVisionModel
from agent.prompt import GUARD_PROMPT, SYSTEM_PROMPT
from demo import DemoRuntime, make_decision, safe_guard
from games.base import load_game
from settings import ModelSettings, Settings
from tasks.runner import run_tasks
from tasks.skills import PROJECT_ROOT, prepare_tasks


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / 'moved project'
    for name in ('browndust2-mail-reward', 'browndust2-start-game'):
        shutil.copytree(PROJECT_ROOT / 'skills' / name, root / 'skills' / name,
                        ignore=shutil.ignore_patterns('__pycache__'))
    return root


def game():
    return load_game(PROJECT_ROOT / 'games', 'browndust2')


def test_missing_skill_binding_never_falls_back_before_device_use(tmp_path):
    config = game()
    config.tasks[0].skill = None
    with pytest.raises(ValueError, match='bound runtime skill'):
        run_tasks(object(), object(), object(), Settings(), config, 'browndust2', tmp_path/'never')
    assert not (tmp_path/'never').exists()


@pytest.mark.parametrize('task_request', [None, 'mail_reward', '邮箱物品领取', '领取邮箱奖励', '领取邮件奖励'])
def test_enabled_request_loads_project_skill(checkout, task_request):
    selected = prepare_tasks(game(), 'browndust2', task_request, checkout)
    assert len(selected) == 1
    task, skill = selected[0]
    assert task.id == 'mail_reward'
    assert skill.name == 'browndust2-mail-reward'
    assert (checkout / skill.source).is_file()
    assert skill.instructions


def test_unknown_request_is_not_treated_as_claim_permission(checkout):
    with pytest.raises(ValueError, match='exactly one'):
        prepare_tasks(game(), 'browndust2', '不要领取邮箱奖励', checkout)


@pytest.mark.parametrize('fault', ['missing', 'wrong-game', 'wrong-package', 'outside'])
def test_invalid_binding_stops_before_device_or_model_use(checkout, fault, tmp_path):
    config = game()
    game_id = 'browndust2'
    if fault == 'missing':
        (checkout / 'skills/browndust2-mail-reward/SKILL.md').unlink()
    elif fault == 'wrong-game':
        game_id = 'another_game'
    elif fault == 'wrong-package':
        config.game.package = 'com.other.game'
    else:
        config.tasks[0].skill = '../../outside'
    # Bare objects have no device/model methods: any attempted use would fail this test.
    with pytest.raises(ValueError):
        run_tasks(object(), object(), object(), Settings(), config, game_id,
                  tmp_path / 'logs', project_root=checkout)
    assert not (tmp_path / 'logs').exists()


def test_skill_edits_are_loaded_on_next_request(checkout):
    before = prepare_tasks(game(), 'browndust2', project_root=checkout)[0][1]
    file = checkout / before.source
    file.write_text(file.read_text() + '\n新页面判断规则：测试标记。\n')
    after = prepare_tasks(game(), 'browndust2', project_root=checkout)[0][1]
    assert after.sha256 != before.sha256
    assert '新页面判断规则：测试标记。' in after.instructions


def test_every_planner_and_guard_call_receives_loaded_skill(checkout, tmp_path, monkeypatch):
    skill = prepare_tasks(game(), 'browndust2', project_root=checkout)[0][1]
    monkeypatch.setenv('SKILL_TEST_KEY', 'offline-test-value')
    calls = []
    plans = 0

    def handler(request):
        nonlocal plans
        body = json.loads(request.content)
        schema = body['response_format']['json_schema']['name']
        system = body['messages'][0]['content']
        context = json.loads(body['messages'][1]['content'][0]['text'])
        assert skill.instructions in system
        assert 'coordinate_space=normalized_1000' in system
        assert context['skill'] == skill.metadata()
        assert '_task_skill' not in context
        calls.append(schema)
        if schema == 'Decision_Coordinates':
            assert SYSTEM_PROMPT in system
            bounds = {'left': 333, 'top': 400, 'right': 667, 'bottom': 600}
            reply = (make_decision(args={'x': 500, 'y': 500}, target_bounds=bounds) if plans < 2
                     else make_decision('finish', target_bounds=bounds))
            plans += 1
        else:
            assert GUARD_PROMPT in system
            assert 'history' not in context
            reply = safe_guard()
        return httpx.Response(200, json={'choices': [{'message': {'content': reply.model_dump_json()},
                                                      'finish_reason': 'stop'}]})

    model = RemoteVisionModel(ModelSettings(name='test', api_key_env='SKILL_TEST_KEY',
                                           coordinate_space='normalized_1000'),
                              httpx.Client(transport=httpx.MockTransport(handler)))
    device = DemoRuntime()
    try:
        results = run_tasks(device, model, model, Settings(), game(), 'browndust2',
                            tmp_path / 'logs', task_id='领取邮箱奖励', project_root=checkout)
    finally:
        model.close()
    result = results[0]
    assert result['status'] == 'completed'
    assert calls == ['Decision_Coordinates', 'GuardVerdict'] * 3
    assert len(device.actions) == 2
    assert result['skill'] == skill.metadata()
    events = [json.loads(line) for line in (Path(result['log_dir']) / 'actions.jsonl').read_text().splitlines()]
    assert events[0]['skill'] == skill.metadata()
    assert json.loads((Path(result['log_dir']) / 'result.json').read_text())['skill'] == skill.metadata()


def test_cli_shows_skill_without_settings_device_or_api(tmp_path, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail('Skill inspection must not access runtime dependencies')
    for name in ['ADB', 'RemoteVisionModel', 'load_settings', 'load_dotenv']:
        monkeypatch.setattr(main, name, forbidden)
    assert main.main(['--config', str(tmp_path / 'missing.yaml'), 'run', 'browndust2',
                      '--task', '领取邮箱奖励', '--show-skill']) == 0
    result = json.loads(capsys.readouterr().out)
    assert result[0]['skill']['name'] == 'browndust2-mail-reward'
    assert result[0]['instructions']
