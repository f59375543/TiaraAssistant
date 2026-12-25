from datetime import timedelta


def execution_day(runtime, now):
    reset = runtime.get("daily_reset_at", "00:00")
    return (now - timedelta(days=1)).date() if now.strftime("%H:%M") < reset else now.date()
