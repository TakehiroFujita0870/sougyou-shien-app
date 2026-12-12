import unittest

from lexical import query_from_segments


class JapaneseLexicalTests(unittest.TestCase):
    def test_same_word_union_as_the_accepted_feasibility_path(self):
        self.assertEqual(query_from_segments([
            ("福島", True), ("で", True), ("小さく", True), ("創業", True), ("したい", True),
            ("福島", True), ("!", False),
        ]), '"福島" OR "小さく" OR "創業"')

    def test_query_operators_and_empty_terms_are_not_injected(self):
        self.assertEqual(query_from_segments([('a" OR x', True), ("事業", True)]), '"事業"')
        with self.assertRaises(ValueError):
            query_from_segments([("したい", True), ("!", False)])
