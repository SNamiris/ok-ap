from dataclasses import dataclass

_DEPRECATED_POLICY_KWARGS = frozenset({"collect_buff_icons"})


@dataclass(frozen=True, init=False)
class CombatPolicy:
    """本场自动动作和状态采集。None 表示沿用宿主的自动动作设置。"""

    auto_dodge: bool | None = None
    auto_parry: bool | None = None
    auto_lock: bool | None = None
    auto_break_shield: bool = False
    allow_preempt: bool = True
    collect_boss: bool = True
    collect_element_marks: bool = True
    collect_skill_cooldowns: bool = True
    collect_events: bool = True
    track_timers: bool = True

    def __init__(
        self,
        auto_dodge: bool | None = None,
        auto_parry: bool | None = None,
        auto_lock: bool | None = None,
        auto_break_shield: bool = False,
        allow_preempt: bool = True,
        collect_boss: bool = True,
        collect_element_marks: bool = True,
        collect_skill_cooldowns: bool = True,
        collect_events: bool = True,
        track_timers: bool = True,
        **deprecated_kwargs: object,
    ) -> None:
        unknown = set(deprecated_kwargs) - _DEPRECATED_POLICY_KWARGS
        if unknown:
            bad = next(iter(sorted(unknown)))
            raise TypeError(f"CombatPolicy.__init__() got an unexpected keyword argument {bad!r}")
        object.__setattr__(self, "auto_dodge", auto_dodge)
        object.__setattr__(self, "auto_parry", auto_parry)
        object.__setattr__(self, "auto_lock", auto_lock)
        object.__setattr__(self, "auto_break_shield", auto_break_shield)
        object.__setattr__(self, "allow_preempt", allow_preempt)
        object.__setattr__(self, "collect_boss", collect_boss)
        object.__setattr__(self, "collect_element_marks", collect_element_marks)
        object.__setattr__(self, "collect_skill_cooldowns", collect_skill_cooldowns)
        object.__setattr__(self, "collect_events", collect_events)
        object.__setattr__(self, "track_timers", track_timers)
