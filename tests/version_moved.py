"""python3 tests/version_moved.py BASE: a change in what the plugin runs needs a new version, or a computer that has the old one never fetches it."""
import json
import subprocess
import sys


def at(ref: str) -> str:
    r = subprocess.run(["git", "show", f"{ref}:.claude-plugin/plugin.json"], capture_output=True, text=True)
    return json.loads(r.stdout)["version"] if r.returncode == 0 else ""


def main(base: str) -> int:
    changed = subprocess.run(["git", "diff", "--name-only", f"{base}...HEAD", "--", "plan", "hooks", "skills", ".claude-plugin", ".codex-plugin"], capture_output=True, text=True, check=True).stdout.split()
    was, now = at(base), at("HEAD")
    print(f"{len(changed)} plugin file(s) changed, version {was or '(none)'} -> {now}")
    if changed and was == now:
        print("The version did not move, so nobody who has the plugin would get this change. Raise it in every manifest.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
