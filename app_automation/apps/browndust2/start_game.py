"""Enter BrownDust2 and return to its unobstructed lobby."""
from .gacha_batch import BATCH_RESULT, CATEGORY_PAGE
from .gacha_perception import HOME_PROMO, POOL, RESULT
from .gacha_startup import (
    STARTUP_ENTRIES, StartupWorkflow, startup_effect, startup_nodes,
)
from .start_game_lobby import LOBBY, StartGameObserver
from tasks.graph import Node
from tasks.workflow import WorkflowViolation


class StartGameWorkflow(StartupWorkflow):
    id = "browndust2-start-game-v1"
    local_verification = True
    preferred_rotation = "portrait"

    def __init__(self, observer):
        lobby = Node("lobby_ready", LOBBY, "finish", "已确认返回游戏大厅", label="游戏大厅")
        return_pages = (("return_category", CATEGORY_PAGE, "lobby_back"),
                        ("return_pool", POOL, "lobby_back"),
                        ("return_single_result", RESULT, "result_back"),
                        ("return_batch_result", BATCH_RESULT, "batch_result_back"))
        entries = (*STARTUP_ENTRIES, "close_promo", *(name for name, _, _ in return_pages), lobby.id)
        after_entry = tuple(name for name in entries if name != "startup_enter")
        nodes = (*startup_nodes(after_entry),
                 Node("close_promo", HOME_PROMO, "back", "关闭大厅通行证弹窗",
                      overlays=("present",), next=after_entry, max_visits=3),
                 *(Node(name, scene, "tap", "点击当前页面的返回箭头，前往大厅",
                        target=target, next=after_entry, max_waits=12, max_visits=2)
                   for name, scene, target in return_pages),
                 lobby)
        super().__init__(observer, nodes, entries, id=self.id)
        self.unclear_frames = self.startup_waits = 0
        self.store = None

    def configure_storage(self, logs_root, identity):
        from .gacha_batch_state import batch_state_path
        self.logs_root = logs_root
        self.state_path = batch_state_path(logs_root, identity)

    def bind_runtime(self, log, session):
        from .gacha_batch import BatchFreeDrawWorkflow
        from .gacha_legacy import ensure_legacy_batches_settled
        from .rules import BrownDustRules
        from runtime.checkpoint import DurableState
        # Hold the same device lock as the draw workflow through lobby verification.
        self.store = DurableState(self.state_path)
        try:
            audit = ensure_legacy_batches_settled(self.logs_root, self.observer)
            log.event("legacy_batch_audit", **audit)
            state = self.store.load()
            if state is not None:
                ledger = BatchFreeDrawWorkflow(self.observer, ()).validated_ledger(BrownDustRules(), state)
                if (ledger.transaction or (ledger.pending and ledger.pending["claim"]["requires_receipt"])
                        or any(not item.get("receipt") for item in state["submissions"].values())):
                    raise WorkflowViolation("抽卡回执待核验，请单独运行每日免费抽卡，先核对原画面")
        except BaseException:
            self.close_runtime()
            raise

    def close_runtime(self):
        if self.store is not None:
            self.store.close()
            self.store = None

    def propose_local(self, observation):
        self.unclear_frames = self.unclear_frames + 1 if observation.classified_scene == "unknown" else 0
        return (self.startup_wait(observation, self.unclear_frames, self.entries)
                or super().propose_local(observation))

    def effect(self, observation):
        return startup_effect(self.pending, observation, super().effect(observation), self.entries,
                              self.closing_signature)


def build_start_game(observer, parameters):
    if parameters:
        raise ValueError("The startup workflow takes no custom parameters")
    return StartGameWorkflow(observer)


def build_startup_observer(binding, root):
    from .gacha import build_gacha_observer
    return StartGameObserver(build_gacha_observer(binding, root).text_backend)
