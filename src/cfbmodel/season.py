"""One monotonic model week for the bowl/playoff slate, after regular weeks."""

POSTSEASON_WEEK = 17


def source_week(week: int) -> tuple[str, int]:
    return ("postseason", week - POSTSEASON_WEEK + 1) if week >= POSTSEASON_WEEK else ("regular", week)


def label(week: int) -> str:
    return "Bowls & Playoff" if week >= POSTSEASON_WEEK else f"Week {week}"
