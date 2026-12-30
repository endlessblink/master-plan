"""A key never leaves through what master-plan says: its output, its errors and its log pass here. The one exception is a key that was made this moment."""
import re
import sys

SECRETS = re.compile(  # also right after a line break as JSON writes it
    r"(?:(?<![A-Za-z0-9_-])|(?<=\\[nrt]))(?:sk-[A-Za-z0-9_-]{16,}|mp_[A-Za-z0-9_-]{30,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----)", re.S)


def without(text: str) -> str:
    return SECRETS.sub("[a key or token was removed here]", text)


class Quiet:
    """A stream like the one it stands for, without keys."""

    def __init__(self, to):
        self.to = to

    def write(self, text: str) -> int:
        self.to.write(without(text))
        return len(text)

    def writelines(self, lines) -> None:
        self.write("".join(lines))  # one that is split between two lines of code is still seen

    def __getattr__(self, name):
        return getattr(self.to, name)


def streams() -> None:
    for name in ("stdout", "stderr"):
        now = getattr(sys, name)
        if now is not None and not isinstance(now, Quiet):
            setattr(sys, name, Quiet(now))


def hand_over(text: str) -> None:
    """A new key is said once, to whoever asked for it to be made."""
    print(text, file=sys.stdout.to if isinstance(sys.stdout, Quiet) else sys.stdout)
