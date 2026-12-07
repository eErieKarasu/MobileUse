from .advisor import advise
from .state import Board

PROJECTION_CONFIG = 'app_automation/apps/sichuan_mahjong/config.yaml'


def analyze_projection(task_id, skill, request):
    if task_id != 'advise' or skill.name != 'sichuan-mahjong-advice':
        raise ValueError('未绑定的四川麻将分析任务')
    board = Board.model_validate(request['board'])
    return {'phase': board.phase, 'candidates': advise(board, request['samples'])}
