"""Tests for CLI error identification and terminal message sanitization."""

import unittest
from types import SimpleNamespace

from aaa.cli.errors import display_message, identify_event, identify_exc


class CliErrorsTests(unittest.TestCase):
    def test_express_lm_studio_500_html_extracts_pre(self) -> None:
        raw = (
            "<!DOCTYPE html>\n"
            '<html lang="en">\n'
            "<head>\n"
            '<meta charset="utf-8">\n'
            "<title>Error</title>\n"
            "</head>\n"
            "<body>\n"
            "<pre>Internal Server Error</pre>\n"
            "</body>\n"
            "</html>"
        )
        out = display_message(raw, "model_provider_error")
        self.assertEqual(
            out,
            "上游渠道错误：Internal Server Error（上游返回 HTML 错误页，详见日志）",
        )
        self.assertNotIn("<html", out.lower())
        self.assertNotIn("<pre", out.lower())

    def test_prefixed_html_error_detected_via_html_and_head_body_tags(self) -> None:
        raw = (
            "Error code: 500 - <html><head><title>Error</title></head>"
            "<body><pre>Internal Server Error</pre></body></html>"
        )
        out = display_message(raw, "model_provider_error")
        self.assertEqual(
            out,
            "上游渠道错误：Internal Server Error（上游返回 HTML 错误页，详见日志）",
        )

    def test_nginx_502_html_extracts_h1(self) -> None:
        raw = (
            "<html>\n"
            "<head><title>502 Bad Gateway</title></head>\n"
            "<body>\n"
            "<center><h1>502 Bad Gateway</h1></center>\n"
            "<hr><center>nginx/1.25.3</center>\n"
            "</body>\n"
            "</html>"
        )
        out = display_message(raw, "model_provider_error")
        self.assertEqual(
            out,
            "上游渠道错误：502 Bad Gateway（上游返回 HTML 错误页，详见日志）",
        )

        cloudflare = (
            "<!DOCTYPE html>\n"
            "<html><head><title>api.example.com | 502</title></head>\n"
            "<body><h1>Bad gateway</h1><p>Host error</p></body></html>"
        )
        self.assertEqual(
            display_message(cloudflare, "model_provider_error"),
            "上游渠道错误：Bad gateway（上游返回 HTML 错误页，详见日志）",
        )

    def test_title_only_and_style_script_with_entities(self) -> None:
        title_only = (
            "<!DOCTYPE html>\n"
            "<html>\n"
            "<head>\n"
            "<title>503 Service Temporarily Unavailable</title>\n"
            "<style>body { color: #333; }</style>\n"
            '<script>var decoy = "<pre>ignored</pre><h1>ignored</h1>";</script>\n'
            "</head>\n"
            "<body><p>Please retry later.</p></body>\n"
            "</html>"
        )
        self.assertEqual(
            display_message(title_only, "model_provider_error"),
            "上游渠道错误：503 Service Temporarily Unavailable（上游返回 HTML 错误页，详见日志）",
        )

        with_entities = (
            "<!DOCTYPE html>\n"
            "<html>\n"
            "<head>\n"
            "<title>Error</title>\n"
            "<style>.msg { display: block; }</style>\n"
            "<script>console.error('hidden');</script>\n"
            "</head>\n"
            "<body>\n"
            "<div>Upstream &amp; proxy rejected &lt;payload&gt;</div>\n"
            "<p>Secondary detail</p>\n"
            "</body>\n"
            "</html>"
        )
        out = display_message(with_entities, "model_provider_error")
        self.assertEqual(
            out,
            "上游渠道错误：Upstream & proxy rejected <payload>（上游返回 HTML 错误页，详见日志）",
        )
        self.assertNotIn("console.error", out)
        self.assertNotIn("display: block", out)

    def test_empty_html_and_overlong_html_summary(self) -> None:
        empty_html = (
            "<!doctype html>\n"
            "<html>\n"
            "<head><title>错误</title><style>body{}</style><script>1+1</script></head>\n"
            "<body><!-- padding -->   </body>\n"
            "</html>"
        )
        self.assertEqual(
            display_message(empty_html, "model_provider_error"),
            "上游渠道错误：HTTP 错误（上游返回 HTML 错误页，详见日志）",
        )

        long_pre = "<!DOCTYPE html><html><body><pre>" + ("A" * 300) + "</pre></body></html>"
        out = display_message(long_pre, "model_provider_error")
        prefix = "上游渠道错误："
        suffix = "（上游返回 HTML 错误页，详见日志）"
        self.assertTrue(out.startswith(prefix))
        self.assertTrue(out.endswith(suffix))
        summary = out[len(prefix) : -len(suffix)]
        self.assertLessEqual(len(summary), 240)
        self.assertTrue(summary.endswith("…"))
        self.assertNotIn("\n", out)

    def test_overlong_and_multiline_non_html_error_truncated(self) -> None:
        long_single = "E" * 520
        out = display_message(long_single, "model_provider_error")
        body = out.removeprefix("上游渠道错误：")
        self.assertTrue(body.endswith("…（详见日志）"))
        self.assertLessEqual(len(body), 400)
        self.assertNotIn("\n", out)

        long_multiline = "\n".join(f"frame {i}: " + ("x" * 30) for i in range(25))
        out_multi = display_message(long_multiline, "model_provider_error")
        body_multi = out_multi.removeprefix("上游渠道错误：")
        self.assertTrue(body_multi.endswith("…（详见日志）"))
        self.assertLessEqual(len(body_multi), 400)
        self.assertNotIn("\n", out_multi)

        short_multiline = "line one\n  line two\nline three"
        self.assertEqual(
            display_message(short_multiline, "model_provider_error"),
            "上游渠道错误：line one line two line three",
        )

    def test_short_plain_and_quiet_errors_unchanged(self) -> None:
        self.assertEqual(
            display_message("429 Too Many Requests", "model_provider_error"),
            "请求太频繁，请稍后重试。",
        )

        exact_400 = "x" * 400
        self.assertEqual(
            display_message(exact_400, "model_provider_error"),
            f"上游渠道错误：{exact_400}",
        )

        self.assertEqual(
            display_message("invalid api key", "model_authentication_error"),
            "密钥无效或无权访问，请用 /provide 检查密钥。",
        )
        self.assertEqual(
            display_message(
                "<!DOCTYPE html><html><body><h1>401 Unauthorized</h1></body></html>",
                "model_authentication_error",
            ),
            "密钥无效或无权访问，请用 /provide 检查密钥。",
        )

        self.assertEqual(display_message("   ", "model_provider_error"), "上游渠道错误")
        self.assertEqual(display_message("boom", None, fallback="启动失败"), "启动失败：boom")

    def test_high_frequency_and_secret_redaction(self):
        from aaa.cli.errors import safe_text

        for reason, action in (("401", "/provide"), ("429 insufficient_quota", "额度"),
                               ("Connection refused", "检查网络"), ("429", "稍后重试")):
            self.assertIn(action, display_message(reason, "model_provider_error"))
        text = display_message("API_KEY=fixture Authorization: Bearer hidden\x1b[2J", None)
        for value in ("fixture", "hidden", "\x1b"):
            self.assertNotIn(value, text)

        slack_tok = "xox" + "b-123456-789012-abcdef"
        redacted = safe_text(
            "https://generativelanguage.googleapis.com/v1/models?key=geminisecret123&alt=json "
            f"https://host.example/x?a=1&key=qsecret456 {slack_tok}"
        )
        for value in ("geminisecret123", "qsecret456", slack_tok):
            self.assertNotIn(value, redacted)
        self.assertIn("&alt=json", redacted)

    def test_identify_helpers_preserve_semantics(self) -> None:
        event = SimpleNamespace(error_type="model_provider_error", error_id="rate_limit")
        self.assertEqual(identify_event(event), ("model_provider_error", "rate_limit"))
        self.assertEqual(identify_event(SimpleNamespace()), (None, None))

        exc = RuntimeError("fail")
        self.assertEqual(identify_exc(exc), ("RuntimeError", None))

        typed_exc = RuntimeError("provider")
        typed_exc.type = "model_provider_error"
        typed_exc.error_id = "upstream_500"
        self.assertEqual(identify_exc(typed_exc), ("model_provider_error", "upstream_500"))


if __name__ == "__main__":
    unittest.main()
