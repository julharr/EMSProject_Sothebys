import importlib.util
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


class ConceptBuildTests(unittest.TestCase):
    def test_concept_page_is_up_to_date_with_the_live_template(self):
        spec = importlib.util.spec_from_file_location("build_concept", ROOT / "tools/build_concept.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        current = (ROOT / "static/concept/index.html").read_text(encoding="utf-8")
        written = {}
        with mock.patch.object(Path, "write_text", lambda self, text, encoding=None: written.setdefault("text", text)):
            mod.build()
        self.assertEqual(written["text"], current,
                         "static/concept/index.html is stale: run python3 tools/build_concept.py")


if __name__ == "__main__":
    unittest.main()
