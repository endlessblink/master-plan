"""This repository is public: no private address, no folder of somebody's own computer and no words of its owner stand in it."""
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FINE = re.compile(r"@(?:users\.noreply\.github\.com|anthropic\.com|example\.\w+|localhost)\b|git@github\.com")


class Private(unittest.TestCase):
    def test_nothing_private_stands_in_the_files(self):
        r = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, encoding="utf-8")
        found = []
        for name in filter(None, r.stdout.split("\0")):
            try:
                text = (ROOT / name).read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for n, line in enumerate(text.splitlines(), 1):
                mail = [m for m in re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", line) if not FINE.search(m)]
                home = re.findall(r"/(?:home|Users|media)/(?!runner\b|you\b|me\b|user\b|x\b)\w+/", line)
                quote = re.search(r"\b(?:his|her|their) words R-\d", line)
                if mail or home or quote:
                    found.append(f"{name}:{n} {mail or home or 'a quote of the owner'}")
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
