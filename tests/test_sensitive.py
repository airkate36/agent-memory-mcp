"""Sensitive-value detection, redaction, preview and summary."""

from __future__ import annotations

import unittest

from tests.support import ROOT  # noqa: F401  (ensures repo root on sys.path)

from agent_memory_mcp import sensitive


class RedactTests(unittest.TestCase):
    def _assert_redacted(self, raw: str, name: str, kind: str | None = None) -> str:
        clean, hits = sensitive.redact(raw)
        self.assertTrue(hits, f"expected a hit for {raw!r}")
        if kind is not None:
            self.assertIn(kind, [h["kind"] for h in hits])
        self.assertIn(f"《已隐去：{name}》", clean)
        return clean

    def test_api_key(self):
        clean = self._assert_redacted("key sk-abcdefghijklmnop123456 here", "密钥", "key")
        self.assertNotIn("abcdefghijklmnop", clean)

    def test_aws_key(self):
        clean = self._assert_redacted("AKIAABCDEFGHIJKLMNOP", "云密钥", "aws")
        self.assertNotIn("ABCDEFGHIJKLMNOP", clean)

    def test_jwt(self):
        token = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature123"
        clean = self._assert_redacted(f"Bearer {token}", "令牌", "jwt")
        self.assertNotIn("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", clean)

    def test_private_key_block(self):
        raw = "before\n-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA1234\nabcdEFGH5678\n-----END RSA PRIVATE KEY-----\nafter"
        clean = self._assert_redacted(raw, "私钥", "private_key")
        self.assertNotIn("MIIEpAIBAAKCAQEA1234", clean)
        self.assertNotIn("abcdEFGH5678", clean)
        self.assertNotIn("END RSA PRIVATE KEY", clean)
        self.assertIn("before", clean)
        self.assertIn("after", clean)

    def test_password_forms(self):
        for raw in ("password: hunter2secret", "密码：hunter2secret", "口令=hunter2secret", "pwd=hunter2secret"):
            clean = self._assert_redacted(raw, "密码")
            self.assertNotIn("hunter2secret", clean)

    def test_passphrase(self):
        clean = self._assert_redacted("口令为 pretty-long-pass", "口令", "passphrase")
        self.assertNotIn("pretty-long-pass", clean)

    def test_verification_code(self):
        clean = self._assert_redacted("验证码：482913", "验证码", "code")
        self.assertNotIn("482913", clean)

    def test_phone(self):
        clean = self._assert_redacted("联系电话 13800138000", "手机号", "phone")
        self.assertNotIn("13800138000", clean)

    def test_address(self):
        raw = "寄到12号3栋502室"
        clean, hits = sensitive.redact(raw)
        self.assertIn("《已隐去：地址》", clean)
        self.assertNotIn("12号3栋", clean)
        self.assertEqual([h["kind"] for h in hits], ["address"])
        self.assertEqual(raw[hits[0]["start"]:hits[0]["end"]], "12号3栋")

    def test_valid_card_redacted(self):
        clean = self._assert_redacted("card 4111 1111 1111 1111 ok", "卡号", "card")
        self.assertNotIn("4111", clean)
        clean = self._assert_redacted("4111111111111111", "卡号", "card")

    def test_invalid_card_luhn_not_redacted(self):
        self.assertFalse(sensitive.is_sensitive("number 4111111111111112"))
        clean, hits = sensitive.redact("number 4111111111111112")
        self.assertEqual(hits, [])
        self.assertEqual(clean, "number 4111111111111112")

    def test_valid_idcard_redacted(self):
        clean = self._assert_redacted("身份证 11010519491231002X", "身份证", "idcard")
        self.assertNotIn("11010519491231002X", clean)

    def test_invalid_idcard_not_redacted(self):
        self.assertFalse(sensitive.is_sensitive("号码 110105194912310021"))

    def test_plain_text_untouched(self):
        text = "今天记得给团队发周报，部署前先备份数据库。"
        self.assertEqual(sensitive.redact(text), (text, []))
        self.assertFalse(sensitive.is_sensitive(text))

    def test_redact_is_idempotent(self):
        raw = "sk-abcdefghijklmnop123456 和 13800138000 和 4111 1111 1111 1111"
        clean, hits = sensitive.redact(raw)
        self.assertEqual(len(hits), 3)
        clean2, hits2 = sensitive.redact(clean)
        self.assertEqual(clean2, clean)
        self.assertEqual(hits2, [])

    def test_summary_counts_only_names_and_numbers(self):
        clean, hits = sensitive.redact("sk-abcdefghijklmnop123456 4111 1111 1111 1111 sk-zzzzzzzzzzzzzzzz9999")
        text = sensitive.summary(hits)
        self.assertIn("密钥×2", text)
        self.assertIn("卡号×1", text)
        self.assertNotIn("abcdefghijklmnop", text)
        self.assertNotIn("4111", text)
        self.assertEqual(sensitive.summary([]), "")

    def test_hits_have_positions_and_sample(self):
        raw = "phone 13800138000 end"
        _clean, hits = sensitive.redact(raw)
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual((hit["start"], hit["end"]), (6, 17))
        self.assertEqual(raw[hit["start"]:hit["end"]], "13800138000")
        self.assertEqual(hit["sample"], "13800138000")
        self.assertEqual(hit["kind"], "phone")

    def test_preview_keeps_placeholder_whole(self):
        raw = "sk-abcdefghijklmnop123456" + "后缀内容" * 100
        clean, hits = sensitive.preview(raw, limit=12)
        self.assertTrue(hits)
        self.assertIn("《已隐去：密钥》", clean)
        self.assertNotIn("sk-abc", clean)
        self.assertNotIn("abcdefghijklmnop", clean)
        self.assertLessEqual(len(clean), 12 + len("《已隐去：密钥》"))

    def test_preview_short_text(self):
        clean, hits = sensitive.preview("普通文本")
        self.assertEqual((clean, hits), ("普通文本", []))


if __name__ == "__main__":
    unittest.main()
