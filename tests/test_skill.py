"""The skill must be self-contained and in sync with the tool it ships."""
import os
import re
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILL = os.path.join(ROOT, "skill", "cpu-profiling")
SHIPPED = ["cpuprof.py", "install.sh", "uninstall.sh", "cpuprof.conf.example", os.path.join("systemd", "cpuprof.service")]


def read(path):
    with open(path, "rb") as f:
        return f.read().replace(b"\r\n", b"\n")


class SkillTests(unittest.TestCase):
    def test_frontmatter(self):
        with open(os.path.join(SKILL, "SKILL.md"), encoding="utf-8") as f:
            text = f.read()
        m = re.match(r"^---\nname: ([a-z0-9-]+)\ndescription: (.+?)\n---\n", text, re.S)
        self.assertIsNotNone(m, "SKILL.md needs YAML frontmatter with name and description")
        self.assertEqual(m.group(1), "cpu-profiling")
        self.assertLess(len(m.group(2)), 1024)
        self.assertLess(len(text.splitlines()), 500)

    def test_bundled_scripts_match_repo(self):
        for rel in SHIPPED:
            self.assertEqual(read(os.path.join(SKILL, "scripts", rel)), read(os.path.join(ROOT, rel)),
                             "%s drifted: run tools/sync_skill.sh" % rel)

    def test_referenced_files_exist(self):
        with open(os.path.join(SKILL, "SKILL.md"), encoding="utf-8") as f:
            text = f.read()
        for ref in set(re.findall(r"`((?:references|scripts)/[\w./-]+)`", text)):
            self.assertTrue(os.path.exists(os.path.join(SKILL, ref.rstrip("/"))), ref)

    def test_every_command_in_skill_exists(self):
        with open(os.path.join(SKILL, "SKILL.md"), encoding="utf-8") as f:
            text = f.read()
        used = set(re.findall(r"cpuprof (status|list|check|gc|query|diff|daemon)\b", text))
        out = subprocess.check_output([sys.executable, os.path.join(SKILL, "scripts", "cpuprof.py"), "--help"],
                                      universal_newlines=True)
        for cmd in used:
            self.assertIn(cmd, out)
        for flag in set(re.findall(r"(--[a-z][a-z-]+)", text)) - {"--purge"}:
            helps = subprocess.check_output([sys.executable, os.path.join(SKILL, "scripts", "cpuprof.py"), "query", "--help"],
                                            universal_newlines=True)
            helps += subprocess.check_output([sys.executable, os.path.join(SKILL, "scripts", "cpuprof.py"), "diff", "--help"],
                                             universal_newlines=True)
            self.assertIn(flag, helps, "SKILL.md mentions unknown flag %s" % flag)


if __name__ == "__main__":
    unittest.main()
