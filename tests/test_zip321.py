import base64
import unittest
import urllib.parse

from zhost import zip321

A = "utest1aaaa"
B = "utest1bbbb"
DID = "0123456789abcdef" * 2


def b64(text):
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


class TestAmount(unittest.TestCase):
    def test_decimal_without_trailing_zeros(self):
        for zat, want in [(1, "0.00000001"), (100_000, "0.001"), (150_000_000, "1.5"),
                          (100_000_000, "1"), (123_456_789, "1.23456789"),
                          (zip321.MAX_ZAT, "21000000")]:
            with self.subTest(zat=zat):
                self.assertEqual(zip321.zec_amount(zat), want)

    def test_rejects_non_int_and_out_of_range(self):
        for bad in (0, -1, True, 1.5, "100", zip321.MAX_ZAT + 1, None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    zip321.zec_amount(bad)


class TestMemo(unittest.TestCase):
    def test_base64url_without_padding(self):
        self.assertEqual(zip321.memo_param(DID), b64(DID))
        self.assertNotIn("=", zip321.memo_param("ab"))
        self.assertEqual(zip321.memo_param("\u00ff\u00fe>"), b64("\u00ff\u00fe>"))  # '-' и '_'

    def test_memo_limit(self):
        zip321.memo_param("x" * 512)
        with self.assertRaises(ValueError):
            zip321.memo_param("x" * 513)


class TestBuild(unittest.TestCase):
    def test_single_payment_uses_path_form(self):
        uri = zip321.build([(A, 100_000, DID, "kzgpu.zcash")])
        self.assertEqual(uri, "zcash:%s?amount=0.001&memo=%s&label=kzgpu.zcash" % (A, b64(DID)))

    def test_several_payments_indexed(self):
        uri = zip321.build([(A, 150_000_000, DID, "kzgpu.zcash"), (B, 5, DID, None)])
        self.assertEqual(uri, "zcash:?address=%s&amount=1.5&memo=%s&label=kzgpu.zcash"
                              "&address.1=%s&amount.1=0.00000005&memo.1=%s" % (A, b64(DID), B, b64(DID)))

    def test_round_trip_with_standard_parser(self):
        uri = zip321.build([(A, 1, DID, "a b&c=d"), (B, 2, None, None), (A + "x", 3, "m", None)])
        scheme, rest = uri.split(":", 1)
        self.assertEqual(scheme, "zcash")
        q = urllib.parse.parse_qs(rest[1:])
        self.assertEqual(q["address"], [A])
        self.assertEqual(q["label"], ["a b&c=d"])
        self.assertEqual(q["address.2"], [A + "x"])
        self.assertNotIn("memo.1", q)
        memo = q["memo"][0]
        self.assertEqual(base64.urlsafe_b64decode(memo + "=" * (-len(memo) % 4)).decode(), DID)

    def test_rejects_transparent_and_bad_input(self):
        bad = [
            [("tmEZhbWHTpdKMw5it8YDspUXSMGQyFwovpU", 1, None, None)],
            [("utest1a?x=1", 1, None, None)],
            [(A, 0, None, None)],
            [(A, 1, "", None)],
            [(A, 1, None, "")],
            [(A, 1, None, "x\ny")],
            [(A, 1, None, "x" * 129)],
            [(A, 1, None)],
            [],
            [(A, 1, None, None)] * 17,
        ]
        for payments in bad:
            with self.subTest(payments=payments[:1]):
                with self.assertRaises(ValueError):
                    zip321.build(payments)


if __name__ == "__main__":
    unittest.main()
