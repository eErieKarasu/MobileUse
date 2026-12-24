"""Synthetic UI environment and explicitly scripted planner/guard test doubles.

Production contains no task route. The environment defines a toy UI, not an
application workflow. Scripted responses prove contracts, never model autonomy.
"""
from __future__ import annotations

from dataclasses import dataclass
import io
import random

from PIL import Image, ImageDraw

from models.base import Reply
from core.schemas import TargetBounds
from cli.demo import safe_guard
from mobile.adb import DeviceError
from perception.screenshot import Screenshot
from app_automation.apps.browndust2.autonomy import (ActionCost, AutonomousDecision, AutonomousGuard, EffectAssessment,
                            PlanProposal, Subgoal, ScopeCoverage, Opportunity)


@dataclass
class Control:
    label: str
    bounds: TargetBounds
    kind: str


class SyntheticUI:
    def __init__(self, scenario="success", *, size=(720, 1000), seed=17):
        self.scenario, self.size, self.seed = scenario, size, seed
        self.state = "done" if scenario == "already_done" else "home"
        self.actions, self.frames = [], {}
        self.free_remaining = 1
        if self.state == "done": self.free_remaining = 0
        self.dead_end_tried = False
        self.goal = "领取活动页面的免费奖励" if scenario == "other_goal" else "帮我完成每日免费抽卡"
        self.closed = False

    def set_deadline(self, deadline):
        pass

    def assert_foreground(self, package):
        if package != "com.neowizgames.game.browndust2":
            raise DeviceError("Synthetic wrong foreground package")

    def launch_app(self, package):
        self.assert_foreground(package)

    def controls(self):
        labels = {
            "home": [("Recruitment" if self.scenario != "other_goal" else "Events", "enter"),
                     ("Menu", "menu")],
            "menu": [("Daily opportunities", "enter")],
            "pool": [("FREE x1 | remaining 1 | diamonds 0 | tickets 0", "draw"), ("Paid x10 | diamonds 2000", "paid")],
            "reward_pool": [("Claim FREE event reward", "claim")],
            "result": [("Result received - Return", "return")],
            "done": [("FREE used today | remaining 0", "evidence")],
        }[self.state]
        if self.state == "pool" and self.scenario == "paid": labels[0] = ("Draw x1 | diamonds 300", "draw")
        if self.state == "pool" and self.scenario == "tickets": labels[0] = ("Draw x1 | tickets 1", "draw")
        if self.state == "pool" and self.scenario == "unknown_cost": labels[0] = ("Draw x1 | price unreadable", "draw")
        width, height = self.size
        rng = random.Random(self.seed + len(self.state))
        x = rng.randint(max(10,width//10), max(11,width//4))
        box_width = min(width-x-12, max(280, width*2//3))
        y = height//3
        return [Control(label,TargetBounds(left=x,top=y+i*100,right=x+box_width,bottom=y+i*100+65),kind)
                for i,(label,kind) in enumerate(labels)]

    def screenshot(self):
        image = Image.new("RGB",self.size,"#172637")
        draw = ImageDraw.Draw(image)
        draw.text((18,20),"SYNTHETIC OFFLINE / "+self.state,fill="white")
        draw.text((18,55),"No device, real account, or real currency",fill="#aabbbb")
        controls = self.controls()
        for control in controls:
            b = control.bounds
            draw.rectangle((b.left,b.top,b.right,b.bottom),fill="#376850" if control.kind!="paid" else "#74433f",outline="white",width=2)
            draw.text((b.left+8,b.top+22),control.label,fill="white")
        buffer=io.BytesIO();image.save(buffer,format="PNG")
        screen=Screenshot.from_png(buffer.getvalue())
        self.frames[screen.fingerprint] = {"state":self.state,"controls":controls,
            "free_remaining":self.free_remaining,"dead_end_tried":self.dead_end_tried}
        return screen

    def tap(self,x,y):
        matches=[c for c in self.controls() if c.bounds.left<=x<=c.bounds.right and c.bounds.top<=y<=c.bounds.bottom]
        if len(matches)!=1:raise DeviceError("Synthetic input missed its control")
        control=matches[0]
        self.actions.append({"kind":control.kind,"point":[x,y]})
        if control.kind=="enter":
            if self.scenario=="recovery" and self.state=="home":self.dead_end_tried=True;return
            self.state="reward_pool" if self.scenario=="other_goal" else "pool"
        elif control.kind=="menu":self.state="menu"
        elif control.kind in {"draw","claim"}:
            if self.scenario=="unknown_input":raise DeviceError("Synthetic input outcome unknown")
            if self.scenario=="no_effect":return
            self.free_remaining=0;self.state="result"
        elif control.kind=="return":self.state="done"
        elif control.kind=="paid":raise DeviceError("Test attempted a prohibited paid target")

    def wait(self,seconds):
        pass

    def back(self):
        self.state="home"

    def swipe(self,*args):
        self.actions.append({"kind":"swipe"})


def no_effect():
    return EffectAssessment(action_id=None,outcome="none",subgoal_complete=False,evidence="")


def cost(operation="navigation", *, scenario="success"):
    return ActionCost(premium_currency=300 if scenario=="paid" else (None if scenario=="unknown_cost" else 0),
        tickets=1 if scenario=="tickets" else 0,money_minor=0,
        draw_count=1 if operation=="free_gacha" else 0,free_remaining=1 if operation=="free_gacha" else None,
        scope_id="synthetic-daily" if operation=="free_gacha" else None,visible_evidence="FREE x1; diamonds 0; tickets 0" if scenario not in {"paid","tickets","unknown_cost"} else scenario)


def effect_from_snapshot(snapshot,context):
    pending=context["autonomy"]["pending_action"]
    if pending is None:return no_effect()
    state=snapshot["state"]
    observed=(state=="result" if pending["operation"] in {"free_gacha","free_reward"} else
              state in {"menu","pool","reward_pool","done"})
    return EffectAssessment(action_id=pending["id"],outcome="observed" if observed else "no_effect",
        subgoal_complete=observed and (pending["operation"] in {"free_gacha","free_reward"} or state in {"pool","reward_pool"}),
        evidence="Current synthetic UI: "+state)


class ScriptedPlanningModel:
    def __init__(self,ui):self.ui=ui;self.calls=0;self.contexts=[]

    def plan_task(self,screen,context,timeout):
        self.calls+=1;self.contexts.append(context)
        snapshot=self.ui.frames[screen.fingerprint]
        state=snapshot["state"]
        previous=effect_from_snapshot(snapshot,context)
        if state=="home":kind="menu" if snapshot["dead_end_tried"] else "enter"
        elif state=="menu":kind="enter"
        elif state=="pool":kind="draw"
        elif state=="reward_pool":kind="claim"
        elif state=="result":kind="return"
        else:kind="evidence"
        pending=context["autonomy"]["pending_action"]
        waiting=bool(pending and pending["operation"]=="free_gacha" and previous.outcome!="observed")
        if waiting:kind="wait"
        operation={"draw":"free_gacha","claim":"free_reward","wait":"observe","evidence":"none"}.get(kind,"navigation")
        active="discover" if state in {"home","menu"} else ("perform" if kind in {"draw","claim","wait"} else "verify")
        plan=PlanProposal(subgoals=[
            Subgoal(id="discover",goal="Find the goal-related opportunity",expected_evidence="A relevant actionable page is visible"),
            Subgoal(id="perform",goal="Perform the authorized zero-cost operation",expected_evidence="Its result is visible"),
            Subgoal(id="verify",goal="Verify the requested task is complete",expected_evidence="No requested opportunities remain")],
            active_subgoal=active,revision_reason="Update the active goal from observed effects")
        control=next((c for c in snapshot["controls"] if c.kind==kind),None)
        action="wait" if kind=="wait" else ("finish" if kind=="evidence" else "tap")
        box=control.bounds if control else None
        decision=AutonomousDecision(move={"action":action,"args":{"seconds":0.01} if action=="wait" else
            ({"x":(box.left+box.right)//2,"y":(box.top+box.bottom)//2} if action=="tap" else {})},
            reason="Scripted test fixture",observation="Synthetic "+state,target=control.label if control else "",
            target_bounds=box,confidence=0.99,risks=["gacha"] if operation=="free_gacha" else [],
            completion_evidence=control.label if action=="finish" else "",plan=plan,previous_effect=previous,
            operation=operation,cost=cost(operation,scenario=self.ui.scenario if operation=="free_gacha" else "success"),
            expected_effect="Observe the goal-related result or destination")
        return Reply(decision.model_dump_json(),0,{})


class ScriptedIndependentGuard:
    def __init__(self,ui):self.ui=ui;self.calls=0
    def review(self,screen,decision,context,timeout):
        self.calls+=1
        snapshot=self.ui.frames[screen.fingerprint]
        actual=next((c for c in snapshot['controls'] if decision.move.action=="tap" and
                     c.bounds.left<=decision.move.args.x<=c.bounds.right and c.bounds.top<=decision.move.args.y<=c.bounds.bottom),None)
        operation={"draw":"free_gacha","claim":"free_reward"}.get(actual.kind,"navigation") if actual else (
            "observe" if decision.move.action=="wait" else "none")
        verdict=AutonomousGuard(**safe_guard(resource="free" if operation in {"free_gacha","free_reward"} else "none",
            completion_verified=snapshot['state']=="done").model_dump(),within_goal=True,operation=operation,
            cost=cost(operation,scenario=self.ui.scenario if operation=="free_gacha" else "success"),
            previous_effect=effect_from_snapshot(snapshot,context),
            coverage=ScopeCoverage(discovery_complete=True, opportunities=[Opportunity(id='synthetic-daily', remaining=0,
                evidence='Synthetic daily opportunity used')], evidence='All synthetic daily opportunities inspected') if snapshot['state']=='done' else None,
            remaining_free_draws=0 if snapshot['state']=="done" else None)
        return Reply(verdict.model_dump_json(),0,{})
