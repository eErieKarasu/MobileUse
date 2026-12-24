from .advisor import advise
from .state import Board

PROJECTION_CONFIG = 'apps/sichuan_mahjong/app.yaml'


def analyze_projection(task_id, skill, request):
    if task_id != 'advise' or skill.identity.game_id != 'sichuan_mahjong':
        raise ValueError('未绑定的四川麻将分析任务')
    board = Board.model_validate(request['board'])
    return {'phase': board.phase, 'candidates': advise(board, request['samples'])}
