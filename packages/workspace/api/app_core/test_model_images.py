"""Check actual Workspace image bytes before passing them to the model Worker."""
import base64
import json
from pathlib import Path

from django.test import SimpleTestCase

from .model_adapter.images import MODEL_INPUT_IMAGE_MAX_BYTES, MODEL_INPUT_IMAGE_MAX_PIXELS, validate_image_bytes


class ModelImageTests(SimpleTestCase):
    def test_frozen_image_corpus_and_limits(self):
        path = Path(__file__).resolve().parents[4] / "tests/fixtures/model_images.json"
        corpus = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(corpus["maxImageBytes"], MODEL_INPUT_IMAGE_MAX_BYTES)
        self.assertEqual(corpus["maxImagePixels"], MODEL_INPUT_IMAGE_MAX_PIXELS)
        for case in corpus["cases"]:
            with self.subTest(content_type=case["contentType"]):
                image = case["preparedPrompt"]["inputImages"][0]
                data = base64.b64decode(image["dataBase64"], validate=True)
                self.assertEqual(case["contentType"], image["contentType"])
                validate_image_bytes(data, image["contentType"])
                with self.assertRaisesRegex(ValueError, "^prepared_prompt_image_content_type_mismatch$"):
                    validate_image_bytes(data, "image/unsupported")
                self.assertLess(len(data), MODEL_INPUT_IMAGE_MAX_BYTES)
                boundary = data.ljust(MODEL_INPUT_IMAGE_MAX_BYTES, b"\0")
                validate_image_bytes(boundary, image["contentType"])
                with self.assertRaisesRegex(ValueError, "^model_input_image_byte_length_invalid$"):
                    validate_image_bytes(boundary + b"\0", image["contentType"])

    def test_invalid_images_fail_before_dispatch(self):
        for data in (b"", b"not an image", b"\x89PNG\r\n\x1a\n"):
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, "^prepared_prompt_image_content_invalid$"):
                validate_image_bytes(data, "image/png")
