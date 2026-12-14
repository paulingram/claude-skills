"""Codex always uses CT6's subagent protocol, independent of local Claude settings."""


def is_teams_mode_available(*args, **kwargs):
    return False


def detect_no_teams_flag(argv):
    return True


def format_dispatch_banner(*args, **kwargs):
    return "CT6 | Codex | SUBAGENTS (Claude Agent Teams unavailable)"


if __name__ == "__main__":
    print(format_dispatch_banner())

_TRUTHY_VALUES = {"1", "true", "yes", "on"}


def _is_truthy(value):
    return str(value).strip().lower() in _TRUTHY_VALUES
