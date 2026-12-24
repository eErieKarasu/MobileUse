"""Read-only Sichuan mahjong advice for saved boards and desktop projections."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import time

from PIL import Image

from core.settings import Settings
from tasks.runner import run_tasks


def add_parser(commands):
    cmd = commands.add_parser('mahjong', help='四川麻将只读分析与投屏识别')
    source = cmd.add_mutually_exclusive_group(required=True)
    source.add_argument('--demo', action='store_true', help='以示例牌局比较候选动作')
    source.add_argument('--benchmark', type=int, metavar='WALLS', help='用指定数量的随机牌墙做四人出牌策略对照')
    cmd.add_argument('--seed', type=int, default=0, help='对照实验的首个牌墙种子')
    cmd.add_argument('--workers', type=int, default=1, help='对照实验并行进程数，默认 1')
    cmd.add_argument('--benchmark-policy', choices=('current', 'tempo'), default='current',
                     help='对照实验使用当前策略，或模拟收益相近时优先牌效的实验策略')
    source.add_argument('--state', type=Path, help='读取牌局快照 JSON')
    source.add_argument('--replay', type=Path, help='依次分析牌谱快照 JSONL')
    source.add_argument('--tiles', type=Path, help='识别裁好的正面牌区域 PNG')
    source.add_argument('--image', type=Path, help='按布局读取一张完整投屏截图')
    source.add_argument('--window', type=int, metavar='ID', help='持续只读分析电脑投屏窗口')
    source.add_argument('--region', type=int, nargs=4, metavar=('X1', 'Y1', 'X2', 'Y2'),
                        help='持续只读分析桌面上指定的投屏矩形')
    cmd.add_argument('--layout', type=Path, help='实际投屏标定布局 JSON，供 --image、--window 或 --region 使用')
    cmd.add_argument('--samples', type=int, default=40, help='每个候选动作的模拟次数，默认 40')
    cmd.add_argument('--json', action='store_true', help='输出全部候选和指标')


def present(board, args):
    from app_automation.apps.sichuan_mahjong.state import label
    result, = run_tasks(None, None, None, Settings(), game_id='sichuan_mahjong', task_id='advise',
                        projection={'board': board.model_dump(), 'samples': args.samples})
    if args.json:
        return json.dumps(result, ensure_ascii=False)
    rows = result['candidates']
    if not rows:
        return '等待下一次决策'
    lines = ['手牌  ' + ' '.join(label(tile) for tile in board.hand)]
    for i, row in enumerate(rows[:3]):
        details = []
        if row.get('reason'):
            details.append(row['reason'])
        if 'ukeire' in row:
            distance = row['shanten']
            details.extend(['听牌' if distance == 0 else f'{distance} 向听',
                            f'有效进张 {row["ukeire"]} 张', f'模拟自摸率 {row["self_draw_rate"]:.0%}'])
        if 'score' in row:
            details.append(f'底分估值 {row["score"]:+.2f}')
        lines.append(('建议  ' if i == 0 else '备选  ') + row['action'] + '　' + '，'.join(details))
    return '\n'.join(lines)


def watch(reader, capture, analyze, emit, interval=.25):
    """Only publish advice if a fresh, independently read frame still agrees."""
    previous = object()
    last_message = None

    def display(message):
        nonlocal last_message
        if message != last_message:
            emit(message)
            last_message = message

    while True:
        try:
            board = reader.observe(capture())
            if board is None:
                display('等待下一次决策')
                previous = None
            elif board != previous:
                display('正在核对当前牌局')
                result = analyze(board)
                latest = reader.observe(capture())
                if board == latest:
                    display(result)
                    previous = board
                else:
                    display('牌局已变化，正在重读')
                    previous = None
        except ValueError as exc:
            display('请核对投屏  ' + str(exc))
            previous = None
        time.sleep(interval)


def run(args):
    from app_automation.apps.sichuan_mahjong.state import Board, label
    from app_automation.apps.sichuan_mahjong.vision import RESOURCES, TableReader, TileReader
    if not 1 <= args.samples <= 512:
        raise ValueError('模拟次数必须在 1 到 512 之间')
    live = args.window is not None or args.region is not None
    if bool(args.layout) != (args.image is not None or live):
        raise ValueError('整桌图片或投屏采集需要配套的 --layout')
    if args.benchmark is not None:
        from app_automation.apps.sichuan_mahjong.benchmark import benchmark
        report = benchmark(args.benchmark, args.seed, args.samples, args.workers, args.benchmark_policy)
        if args.json:
            print(json.dumps(report, ensure_ascii=False))
        else:
            print(f'{report["walls"]} 副牌墙，{report["games"]} 局，{report["paired_seats"]} 个同牌同座对照')
            print(f'AI 每局净得分相对基础策略 {report["net_gain_per_game"]:+.3f} 倍底分')
            if report['wall_bootstrap_95'] is not None:
                low, high = report['wall_bootstrap_95']
                print(f'按牌墙重采样的 95% 区间 [{low:+.3f}, {high:+.3f}]')
            print(f'胡牌率  AI {report["win_rate"]:.1%}，基础策略 {report["baseline_win_rate"]:.1%}')
            print(f'每局放炮次数  AI {report["deals_in_per_game"]:.2f}，基础策略 {report["baseline_deals_in_per_game"]:.2f}')
        return 0
    if args.tiles:
        with Image.open(args.tiles) as image:
            tiles = TileReader().read(image)
        if not tiles:
            raise ValueError('此区域没有可辨认的正面牌')
        print(json.dumps(tiles) if args.json else ' '.join(map(label, tiles)))
        return 0
    if args.demo or args.state:
        board = Board.model_validate_json((args.state or RESOURCES/'example-board.json').read_bytes())
        print(present(board, args))
        return 0
    if args.replay:
        with args.replay.open(encoding='utf-8') as stream:
            for i, line in enumerate(stream, 1):
                if line.strip():
                    try:
                        print(present(Board.model_validate_json(line), args))
                    except ValueError as exc:
                        raise ValueError(f'回放第 {i} 行：{exc}') from exc
        return 0
    reader = TableReader(args.layout)
    if args.image:
        with Image.open(args.image) as source:
            board = reader.observe(source)
        print(present(board, args) if board else '等待下一次决策')
        return 0

    from PIL import ImageGrab
    from subprocess import CalledProcessError
    if args.region:
        x1, y1, x2, y2 = args.region
        if x2 <= x1 or y2 <= y1:
            raise ValueError('投屏矩形的右下角必须在左上角之后')
        def capture():
            return ImageGrab.grab(bbox=(x1, y1, x2, y2))
    else:
        import inspect
        if (args.window <= 0 or sys.platform not in ('darwin', 'win32')
                or 'window' not in inspect.signature(ImageGrab.grab).parameters):
            raise ValueError('当前环境无法按窗口编号采集，可使用 --region')
        def capture():
            return ImageGrab.grab(window=args.window)
    try:
        watch(reader, capture, lambda board: present(board, args), lambda text: print(text, flush=True))
    except (OSError, RuntimeError, CalledProcessError) as exc:
        raise ValueError('无法采集投屏，请检查窗口和屏幕录制权限') from exc
    return 0
