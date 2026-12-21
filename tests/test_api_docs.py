import json
import re
import unittest
from pathlib import Path

from confluxia.api import create_app


class ApiDocumentationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = create_app().openapi()
        cls.operations = {
            (method.upper(), path): operation
            for path, methods in cls.schema["paths"].items()
            for method, operation in methods.items()
            if method in {"get", "post", "put", "patch", "delete", "head", "options", "trace"}
        }

    def test_each_endpoint_has_one_documented_category(self):
        used = set()
        for (method, path), operation in self.operations.items():
            with self.subTest(method=method, path=path):
                self.assertEqual(len(operation.get("tags", [])), 1)
                category = operation["tags"][0]
                used.add(category)
                self.assertEqual(category == "Administration", path.startswith("/v1/admin/"))
                self.assertTrue(operation.get("summary"))
                self.assertTrue(operation.get("description"))
        self.assertCountEqual([tag["name"] for tag in self.schema["tags"]], used)

    def test_every_response_has_a_shape(self):
        for (method, path), operation in self.operations.items():
            with self.subTest(method=method, path=path):
                schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
                self.assertTrue(schema, "Add the route to RESPONSES in confluxia/schemas.py")
        for reference in re.findall(r"#/components/schemas/(\w+)", json.dumps(self.schema)):
            self.assertIn(reference, self.schema["components"]["schemas"])

    def test_readme_matches_openapi_categories(self):
        readme = Path(__file__).resolve().parents[1] / "README.md"
        directory = readme.read_text(encoding="utf-8").split("## API\n", 1)[1].split("\n## ", 1)[0]
        rows = []
        category = None
        for line in directory.splitlines():
            if line.startswith("### "):
                category = line[4:]
            elif match := re.match(r"\| `([A-Z]+) (/[^`]+)` \|", line):
                rows.append((*match.groups(), category))
        expected = [(method, path, op["tags"][0]) for (method, path), op in self.operations.items()]
        self.assertCountEqual(rows, expected)
