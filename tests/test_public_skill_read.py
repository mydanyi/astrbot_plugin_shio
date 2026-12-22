
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot_plugin_shio import main
from astrbot_plugin_shio.core import skill_read


class ScopedSkillTest(unittest.TestCase):
    def test_projection(self):
        request = SimpleNamespace(func_tool=ToolSet(tools=[
            FunctionTool(name="astrbot_file_read_tool", description="read", parameters={}),
            FunctionTool(name="astr_kb_search", description="search", parameters={}),
        ]))
        settings = SimpleNamespace(_capability_visibility_settings=lambda: {
            "ordinary_skill_names": ["public-faq", "../outside"],
        })
        member = SimpleNamespace(is_master=False, is_private=False, sender_id="123")
        main.ShioPlugin._project_group_visible_tools(settings, member, request)
        self.assertEqual(
            [tool.name for tool in request.func_tool.tools],
            ["astr_kb_search", "shio_read_public_skill"],
        )
        self.assertEqual(request.func_tool.tools[-1].parameters["properties"]["skill_name"]["enum"],
                         ["public-faq"])
        self.assertIsNone(skill_read.public_skill_tool(None))
        self.assertIsNone(skill_read.public_skill_tool(["../out", ".", True]))

    def test_only_named_active_local_skill(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch) / "skills"
            source = root / "public-faq" / "SKILL.md"
            source.parent.mkdir(parents=True)
            source.write_text("Public FAQ", encoding="utf-8")
            other = root / "other" / "SKILL.md"
            other.parent.mkdir()
            other.write_text("Other skill", encoding="utf-8")

            manager = skill_read.SkillManager(skills_root=str(root))
            manager.config_path = str(Path(scratch) / "skills-config.json")
            selected = skill_read.public_skill_tool(["public-faq"])
            with patch.object(skill_read, "SkillManager", return_value=manager):
                ask = lambda name: asyncio.run(selected.call(None, name))
                self.assertEqual(ask("public-faq"), "Public FAQ")
                self.assertEqual(ask("other"), skill_read._UNAVAILABLE)
                self.assertEqual(ask("../other"), skill_read._UNAVAILABLE)
                Path(manager.config_path).write_text(
                    json.dumps({"skills": {"public-faq": {"active": False}}}),
                    encoding="utf-8",
                )
                self.assertEqual(ask("public-faq"), skill_read._UNAVAILABLE)
                Path(manager.config_path).unlink()
                source.unlink()
                source.symlink_to(other)
                self.assertEqual(ask("public-faq"), skill_read._UNAVAILABLE)
                source.unlink()
                source.write_text("a" * (skill_read._MAX_SKILL_BYTES + 1), encoding="utf-8")
                self.assertEqual(ask("public-faq"), skill_read._UNAVAILABLE)


if __name__ == "__main__":
    unittest.main()
