"""Bound ineffective attempts by physical region and observed effects, not pixels."""
from __future__ import annotations

from math import hypot


class RecoveryRequired(ValueError):
    pass


class RecoveryLedger:
    def __init__(self, maximum=2):
        self.maximum = maximum
        self.seen = set()
        self.failures = []
        self.generation = 0

    def settle(self, journal, width, height):
        updates = []
        for record in journal:
            if record['id'] in self.seen or record['outcome'] not in {'observed','unexpected','no_effect'}:
                continue
            if record['claim']['requires_receipt']:
                continue  # Unknown resource effects remain governed by the resource ledger.
            self.seen.add(record['id'])
            if record['outcome'] == 'no_effect':
                move = record['move']
                if move['action'] == 'tap':
                    p = move['args']
                    self.failures.append(dict(action_id=record['id'],generation=self.generation,
                        x=p['x']/width,y=p['y']/height,evidence=record.get('evidence','')))
                    updates.append(record['id'])
            else:
                # An independently observed UI effect, never a new pixel hash or plan revision.
                self.generation += 1
        return updates

    def check(self, decision, width, height):
        if decision.move.action != 'tap':
            return
        p = decision.move.args
        x,y = p.x/width,p.y/height
        repeated = [f for f in self.failures if f['generation']==self.generation
                    and hypot(f['x']-x,f['y']-y) <= .035]
        consecutive = [f for f in self.failures if f['generation']==self.generation]
        if len(consecutive) >= self.maximum*2:
            raise RecoveryRequired('Navigation recovery budget exhausted without an observed UI effect: wait or stop')
        if len(repeated) >= self.maximum:
            raise RecoveryRequired('Repeated ineffective target region: obtain a different grounded target, wait or stop')

    def context(self):
        return dict(failed_regions=self.failures[-16:],generation=self.generation,
                    maximum_attempts_per_region=self.maximum,
                    instruction='no_effect requires fresh localization. Small coordinate changes, renamed targets, higher confidence and plan revisions do not clear failed regions. Do not retry an unknown resource result.')
