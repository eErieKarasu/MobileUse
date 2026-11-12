"""Mail-specific interpretation of generic facts, never part of the vision prompt."""
from __future__ import annotations

import re
from dataclasses import dataclass

from games.browndust2.mail import MailWorkflow
from perception.observation import ScreenObservation, VisualElement
from perception.text import normalized_text


def normalized(text: str) -> str:
    return normalized_text(text)


@dataclass(frozen=True)
class MailFacts:
    observation: ScreenObservation
    source_keys: dict[str, str]


def interpret_mail(raw: ScreenObservation) -> MailFacts:
    """Require explicit conjunctions, stop on missing/duplicate/conflicting facts.

    Text matching is deliberately bounded. Unknown wording is new calibration
    work, not a reason to guess. Host evidence/overlay metadata remain intact.
    """
    page, targets, dependencies = "unknown", {}, []
    elements = raw.elements

    def matches(words, roles=None):
        values = {normalized(s) for s in words}
        return [e for e in elements if (roles is None or e.role in roles) and
                (normalized(e.text or "") in values or normalized(e.name) in values)]

    def one(words, roles=None):
        found = matches(words, roles)
        return found[0] if len(found) == 1 else None

    title = matches({"普通邮箱", "普通郵箱"}, {"text"})
    claim = one({"全部领取", "全部領取"}, {"button"})
    empty = one({"尚未收到邮件", "尚未收到郵件", "没有邮件", "沒有郵件"}, {"text"})
    reward = one({"REWARD", "获得奖励", "獲得獎勵"}, {"text"})
    dismiss = one({"点击画面即可返回", "點擊畫面即可返回"}, {"text", "button"})
    mail = one({"邮件", "郵件", "邮箱", "郵箱", "信封", "envelope", "mail"}, {"icon", "button"})
    counter_elements = [e for e in elements
                if e.role == "text" and re.fullmatch(r"\d+/100", normalized(e.text or ""))]
    counters = [normalized(e.text or "") for e in counter_elements]
    dialogs = [e for e in elements if e.role == "dialog"]

    # Generic scene_id supplied by another backend is not mail evidence.
    if not raw.uncertainties and not dialogs:
        if reward and dismiss and raw.overlay_state == "present" and not (title or empty or claim or mail):
            page, targets = "reward", {"dismiss_reward": dismiss}
            dependencies = [reward, dismiss]
        elif raw.overlay_state == "not_observed" and not (reward or dismiss):
            if title and claim and len(counters) == 1:
                if empty and counters[0] == "0/100" and claim.enabled is False:
                    page, targets = "mail_empty", {"empty_evidence": empty}
                    dependencies = [*title, claim, empty, *counter_elements]
                elif not empty and counters[0] != "0/100" and claim.enabled is True:
                    page, targets = "mail_available", {"claim_all": claim}
                    dependencies = [*title, claim, *counter_elements]
            elif mail and not (title or empty or claim or counters):
                page, targets = "home", {"open_mail": mail}
                dependencies = [mail]
    if raw.uncertain_for({e.key for e in dependencies}):
        page, targets = "unknown", {}
    # Unknown enabled/occlusion is not positive action evidence in this backend.
    if any(e.occluded is not False or (k != "empty_evidence" and e.enabled is not True
            and e.role != "text") for k, e in targets.items()):
        page, targets = "unknown", {}
    remap = {e.key: label for label, e in targets.items()}
    aliases = [VisualElement.model_validate({**e.model_dump(), "key": remap.get(e.key, e.key)}) for e in elements]
    uncertainties = [u.model_copy(update={"element_key": remap.get(u.element_key, u.element_key)})
                     for u in raw.uncertainty_items]
    projected = ScreenObservation.model_validate({**raw.model_dump(), "scene_id": page if page != "unknown" else None,
        "scene_status": "known" if page != "unknown" else "unknown", "elements": aliases,
        "uncertainty_items": uncertainties,
        "diagnostics": [*raw.diagnostics, "Mail stage derived from visible facts: " + page]})
    return MailFacts(projected, {k: e.key for k, e in targets.items()})


class SemanticMailWorkflow(MailWorkflow):
    id = "browndust2-mail-facts-v1"

    def __init__(self, observer):
        super().__init__(observer)
        self.raw_observation = None
        self.source_keys = {}

    @property
    def target_key(self):
        return self.source_keys.get(self.planned_label)

    def project(self, observation):
        return interpret_mail(observation).observation

    def propose_local(self, observation):
        self.raw_observation = observation
        self.source_keys = interpret_mail(observation).source_keys
        return super().propose_local(observation)

    def requires_review(self, decision):
        # Visual fact proposals originate in a remote model even when their
        # bounds were grounded locally. Keep the independent review.
        return decision.move.action not in {'wait', 'stop'}

    def context(self):
        return {**super().context(), "raw_observation": self.raw_observation.model_dump()
                if self.raw_observation else None, "source_target_key": self.target_key}


def build_semantic_mail_workflow(observer, parameters):
    if parameters:
        raise ValueError("The semantic mail adapter does not accept workflow parameters")
    return SemanticMailWorkflow(observer)
