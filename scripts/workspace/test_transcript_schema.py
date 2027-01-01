"""Stored transcript contracts must remain readable without a Rust toolchain."""
import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import unittest


spec = importlib.util.spec_from_file_location(
    "transcript_schema", Path(__file__).with_name("transcript-schema.py")
)
contract = importlib.util.module_from_spec(spec)
spec.loader.exec_module(contract)


class TranscriptSchemaTests(unittest.TestCase):
    def test_every_envelope_has_samples_and_blocks_are_present(self):
        contract.check()
        def load(name):
            return json.loads((contract.FIXTURES / name).read_text(encoding="utf-8"))

        samples = load("transcript_envelopes.samples.json")
        self.assertEqual(samples.keys(), load("transcript_envelopes.schema.json").keys())
        self.assertEqual(len(samples), 8)
        self.assertTrue(all(samples.values()))
        self.assertTrue(load("transcript_block.samples.json"))

    def test_check_rejects_changed_or_missing_contracts_without_writing(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = Path(temporary) / "contracts"
            shutil.copytree(contract.FIXTURES, fixture)
            for name in contract.FROZEN:
                path = fixture / name
                with self.subTest(name=name):
                    path.write_bytes(b"{}")
                    with self.assertRaisesRegex(ValueError, name):
                        contract.check(fixture)
                    self.assertEqual(path.read_bytes(), b"{}")
                    path.unlink()
                    with self.assertRaises(FileNotFoundError):
                        contract.check(fixture)
                    shutil.copyfile(contract.FIXTURES / name, path)


if __name__ == "__main__":
    unittest.main()
