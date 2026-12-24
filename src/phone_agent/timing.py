"""Wall duration of consecutive dashboard phases, independent of nested diagnostic probes."""
from time import monotonic_ns


def segment(step):
    """Map the currently running operation to a display row and a phase name."""
    status = step['status']
    if step['action'] != 'search':
        if step['action'] == 'observe':
            return 'main', '观察与定位'
        if step['action'] == 'skill_authorization':
            return 'main', '技能授权' if status == 'reviewing' else '收尾'
        return 'main', {'reviewing': '审查与准备', 'executing': '执行操作',
                        'verifying': '核验结果', 'executed': '等待反馈'}.get(status, '收尾')

    receipts = step.get('receipts', [])
    if step.get('result_source') == 'visual':
        return 'result', '视觉核验结果页'
    if receipts and receipts[-1] in ('点击搜索按钮', '使用键盘搜索'):
        return 'result', '等待结果与系统核验'
    if step.get('search_input'):
        return 'submit', '提交搜索' if status == 'executing' else '定位提交控件'
    if receipts and receipts[-1] in ('输入搜索词', '全选并粘贴搜索词'):
        return 'input', '读回核对'
    if status == 'executing':
        if step.get('operation') in ('输入搜索词', '全选并粘贴搜索词'):
            return 'input', '输入前检查与写入'
        return f'receipt:{len(receipts)}', '执行操作'
    return 'input', '定位与确认搜索框'


class TurnTiming:
    """Keep only phase boundaries. Corrections to earlier steps never rewind the clock."""

    def __init__(self):
        self.start = monotonic_ns()
        self.phases = []
        self.elapsed = None

    def _offset(self):
        return (monotonic_ns() - self.start) // 1_000_000

    def record(self, step):
        if self.elapsed is not None:
            return
        number = step['number']
        slot, label = segment(step)
        if not self.phases:
            self.phases.append(dict(number=number, slot='main', label='任务准备', at_ms=0))
        prior = self.phases[-1]
        if number < prior['number'] or (prior['number'], prior['slot'], prior['label']) == (number, slot, label):
            return
        self.phases.append(dict(number=number, slot=slot, label=label, at_ms=self._offset()))

    def finish(self):
        self.elapsed = self._offset()
