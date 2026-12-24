"""BrownDust2 ordinary-mail workflow and its application receipts."""
from __future__ import annotations

from perception.observation import ObservationProvider
from tasks.graph import GraphWorkflow, Node


MAIL_NODES = (
    Node('open-mail', 'home', 'tap', '点击主页右上角的邮箱按钮', target='open_mail', label='邮件入口',
         next=('claim-mail', 'initial-empty')),
    Node('claim-mail', 'mail_available', 'tap', '点击普通邮箱右下角的「全部领取」', target='claim_all',
         label='全部领取', next=('dismiss-reward',), review=True, max_visits=1),
    Node('dismiss-reward', 'reward', 'tap', '关闭本次邮件奖励展示并确认邮箱', target='dismiss_reward',
         label='点击画面即可返回', overlays=('not_observed', 'present'), next=('claimed-empty',)),
    Node('initial-empty', 'mail_empty', 'finish', '已无可领取邮件。普通邮箱显示 0/100，「全部领取」已禁用。',
         target='empty_evidence', label='尚未收到邮件'),
    Node('claimed-empty', 'mail_empty', 'finish', '已领取邮箱物品。奖励展示已确认，返回普通邮箱后显示 0/100，「全部领取」已禁用。',
         target='empty_evidence', label='尚未收到邮件'),
)


class MailWorkflow(GraphWorkflow):
    id = 'browndust2-mail-v1'

    def __init__(self, observer: ObservationProvider):
        super().__init__(observer, MAIL_NODES, ('open-mail', 'claim-mail', 'initial-empty'), id=self.id)
        self.claim_attempted = False
        self.reward_seen = False
        self.dismissed = False

    def effect(self, observation):
        effect = super().effect(observation)
        if effect and effect.after == 'unknown':
            return effect.model_copy(update={'status': 'unexpected'})
        return effect

    def action_dispatched(self, node):
        if node.id == 'claim-mail':
            self.claim_attempted = True

    def transition_observed(self, node):
        if node.id == 'claim-mail':
            self.reward_seen = True
        if node.id == 'dismiss-reward':
            self.dismissed = True

    def requires_review(self, decision):
        # Animated lobbies and variable reward artwork use structural image
        # evidence. Review the entire current screen before these taps.
        return (super().requires_review(decision) or
                bool(self.node and self.node.id in {'open-mail', 'dismiss-reward'} and
                     any(item.source == 'image' for item in self.observation.evidence)))

    def complete(self, observation):
        super().complete(observation)
        self.completion_outcome = 'claimed' if self.claim_attempted else 'already_empty'

    def context(self):
        return {**super().context(), 'claim_attempted': self.claim_attempted, 'reward_seen': self.reward_seen}


def build_mail_workflow(observer: ObservationProvider, parameters: dict) -> MailWorkflow:
    if parameters:
        raise ValueError('The mail-v1 adapter does not accept workflow parameters')
    workflow = MailWorkflow(observer)
    workflow.preferred_rotation = "portrait"  # The registered mail templates use the portrait layout.
    return workflow
