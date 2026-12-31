"""Validate uploaded image headers and byte limits before Worker dispatch."""

import warnings
from io import BytesIO

from PIL import Image, UnidentifiedImageError


MODEL_INPUT_IMAGE_MAX_BYTES = 10 * 1024 * 1024
MODEL_INPUT_IMAGE_MAX_PIXELS = 100_000_000
CONTENT_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}


def validate_image_bytes(data, expected_type):
    if len(data) > MODEL_INPUT_IMAGE_MAX_BYTES:
        raise ValueError("model_input_image_byte_length_invalid")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data), formats=list(CONTENT_TYPES)) as decoded:
                width, height = decoded.size
                content_type = CONTENT_TYPES[decoded.format]
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as error:
        raise ValueError("prepared_prompt_image_content_invalid") from error
    if width <= 0 or height <= 0 or width * height > MODEL_INPUT_IMAGE_MAX_PIXELS:
        raise ValueError("model_input_image_dimensions_invalid")
    if content_type != expected_type:
        raise ValueError("prepared_prompt_image_content_type_mismatch")
