class TiaraError(RuntimeError):
    pass


class Cancelled(TiaraError):
    pass


class SkipTask(TiaraError):
    def __init__(self, message="", decision_frame=None):
        super().__init__(message)
        self.decision_frame = decision_frame


class BreakRepeat(TiaraError):
    pass


class NavigationError(TiaraError):
    pass


class EquipmentFull(TiaraError):
    def __init__(self, message="装备仓库已满，请整理装备后重新运行"):
        super().__init__(message)


class DayChanged(NavigationError):
    pass


class RunBusyError(TiaraError):
    pass
