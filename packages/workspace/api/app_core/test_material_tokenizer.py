"""Keep the material token stream independent of Jieba's process-wide cache."""
from io import BytesIO
import marshal
from unittest import TestCase
from unittest.mock import patch

import jieba

from .material_query_terms import iter_terms, query_terms


class MaterialTokenizerTests(TestCase):
    def test_stale_default_dictionary_cannot_change_document_or_query_terms(self):
        text = "青藤项目"
        stale = jieba.Tokenizer.gen_pfdict(BytesIO(f"{text} 100 n\n".encode()))
        with (
            patch.object(jieba.dt, "initialized", False),
            patch.object(jieba.dt, "FREQ", {}),
            patch.object(jieba.dt, "total", 0),
        ):
            with (
                patch("os.path.isfile", return_value=True),
                patch("builtins.open", return_value=BytesIO(marshal.dumps(stale))),
            ):
                jieba.dt.initialize()
            self.assertEqual(list(jieba.cut_for_search(text)), [text])
            self.assertEqual(list(iter_terms(text)), ["青藤", "项目"])
            self.assertEqual(query_terms(text), ["青藤", "项目"])
