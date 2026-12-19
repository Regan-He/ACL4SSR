import contextlib
import io
import json
import unittest
from datetime import datetime
from unittest import mock

import requests

from scripts.notify import Notifier

WEBHOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=ab-12"


class NotifierTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("scripts.notify.requests.Session")
        self.session_factory = patcher.start()
        self.addCleanup(patcher.stop)
        self.session = self.session_factory.return_value
        self.response = self.session.post.return_value
        self.response.status_code = 200
        self.response.json.return_value = {"errcode": 0, "errmsg": "ok"}

    def test_markdown_preserves_unicode_quotes_backslashes_and_file_list(self):
        instant = datetime(2026, 12, 19, 8, 9, 10)
        message = '共有 "两个" 文件变化\\下一行\n继续'
        files = ['QuantumultX/带 空格.list', 'QuantumultX/quote"\\.list']
        with mock.patch("scripts.notify.datetime") as clock, Notifier(WEBHOOK) as notifier:
            clock.now.return_value = instant
            self.assertTrue(notifier.send(message, "#228B22", files=files))
        call = self.session.post.call_args
        self.assertEqual(call.args, (WEBHOOK,))
        self.assertEqual(call.kwargs["timeout"], (10, 20))
        self.assertFalse(call.kwargs["allow_redirects"])
        payload = call.kwargs["json"]
        self.assertEqual(payload, {
            "msgtype": "markdown",
            "markdown": {"content": (
                '[Regan-He/ACL4SSR](https://github.com/Regan-He/ACL4SSR)\n\n'
                f'> **<font color="#228B22">{message}</font>**\n\n'
                '> <font color="#DB7093">1. QuantumultX/带 空格.list</font>\n'
                '> <font color="#DB7093">2. QuantumultX/quote"\\.list</font>\n\n'
                '> <font color="#6A5ACD">操作时间：2026-12-19 08:09:10</font>'
            )},
        })
        # Exercise requests' actual JSON encoder, without sending the prepared request.
        prepared = requests.Request("POST", WEBHOOK, json=payload).prepare()
        body = prepared.body
        if not isinstance(body, bytes):
            self.fail("Prepared request body must be bytes")
        self.assertEqual(json.loads(body), payload)
        self.response.close.assert_called_once_with()
        self.session.close.assert_called_once_with()

    def test_empty_url_skips_notification_and_does_not_create_session(self):
        with Notifier("") as notifier:
            self.assertTrue(notifier.send("完成", "#228B22"))
        self.session_factory.assert_not_called()

    def test_rejects_invalid_urls_without_printing_credentials(self):
        for url in (
            "http://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=ab-12",
            WEBHOOK + "&extra=1",
            WEBHOOK + "\n",
            WEBHOOK.replace("qyapi.weixin.qq.com", "qyapi.weixin.qq.com.example.test"),
            WEBHOOK.replace("ab-12", "invalid-secret-value"),
        ):
            with self.subTest(url=url), contextlib.redirect_stderr(io.StringIO()) as output:
                with Notifier(url) as notifier:
                    self.assertFalse(notifier.send("完成", "#228B22"))
                self.assertIn("格式不正确", output.getvalue())
                self.assertNotIn(url, output.getvalue())
                self.assertNotIn("ab-12", output.getvalue())
                self.assertNotIn("invalid-secret-value", output.getvalue())
        self.session_factory.assert_not_called()

    def test_reuses_session_and_keeps_environment_proxy_defaults(self):
        with Notifier(WEBHOOK) as notifier:
            self.assertTrue(notifier.send("开始", "#FF00FF"))
            self.assertTrue(notifier.send("完成", "#228B22"))
        self.session_factory.assert_called_once_with()
        self.assertEqual(self.session.post.call_count, 2)
        self.assertEqual(self.response.close.call_count, 2)
        self.session.close.assert_called_once_with()
        self.assertNotIn("trust_env", self.session.__dict__)
        self.session.mount.assert_not_called()

    def test_request_failures_are_not_retried_or_leaked(self):
        for error in (requests.Timeout(WEBHOOK), requests.ConnectionError(WEBHOOK)):
            self.session.post.reset_mock()
            self.session.post.side_effect = error
            with self.subTest(error=type(error).__name__), contextlib.redirect_stderr(io.StringIO()) as output:
                with Notifier(WEBHOOK) as notifier:
                    self.assertFalse(notifier.send("完成", "#228B22"))
                self.session.post.assert_called_once()
                self.assertEqual(self.session.post.call_args.kwargs["timeout"], (10, 20))
                self.assertIn(type(error).__name__, output.getvalue())
                self.assertNotIn(WEBHOOK, output.getvalue())
                self.assertNotIn("ab-12", output.getvalue())

    def test_http_errors_do_not_abort_or_decode_response(self):
        self.response.raise_for_status.side_effect = requests.HTTPError(WEBHOOK)
        with contextlib.redirect_stderr(io.StringIO()) as output, Notifier(WEBHOOK) as notifier:
            self.assertFalse(notifier.send("完成", "#228B22"))
        self.response.json.assert_not_called()
        self.response.close.assert_called_once_with()
        self.assertNotIn(WEBHOOK, output.getvalue())

    def test_business_error_and_unexpected_json_are_isolated(self):
        for result in ({"errcode": 93000, "errmsg": WEBHOOK}, {"errcode": False},
                       {"errcode": "0"}, {}, [], None):
            self.response.json.return_value = result
            with self.subTest(result=result), contextlib.redirect_stderr(io.StringIO()) as output:
                with Notifier(WEBHOOK) as notifier:
                    self.assertFalse(notifier.send("完成", "#228B22"))
                self.assertNotIn(WEBHOOK, output.getvalue())
                self.assertNotIn("ab-12", output.getvalue())

    def test_json_errors_and_redirects_are_isolated(self):
        self.response.json.side_effect = ValueError(WEBHOOK)
        with contextlib.redirect_stderr(io.StringIO()) as output, Notifier(WEBHOOK) as notifier:
            self.assertFalse(notifier.send("完成", "#228B22"))
        self.assertNotIn(WEBHOOK, output.getvalue())
        self.response.status_code = 302
        self.response.json.reset_mock()
        with contextlib.redirect_stderr(io.StringIO()), Notifier(WEBHOOK) as notifier:
            self.assertFalse(notifier.send("完成", "#228B22"))
        self.response.json.assert_not_called()

    def test_close_is_idempotent_and_does_not_hide_caller_exceptions(self):
        notifier = Notifier(WEBHOOK)
        self.assertTrue(notifier.send("开始", "#FF00FF"))
        notifier.close()
        notifier.close()
        self.session.close.assert_called_once_with()
        with self.assertRaisesRegex(RuntimeError, "caller"), Notifier(WEBHOOK):
            raise RuntimeError("caller")

    def test_cleanup_failure_does_not_interrupt_update(self):
        self.response.close.side_effect = requests.RequestException(WEBHOOK)
        self.session.close.side_effect = requests.RequestException(WEBHOOK)
        with contextlib.redirect_stderr(io.StringIO()) as output, Notifier(WEBHOOK) as notifier:
            self.assertTrue(notifier.send("完成", "#228B22"))
        self.assertIn("关闭通知", output.getvalue())
        self.assertNotIn(WEBHOOK, output.getvalue())

    def test_interruption_during_post_propagates_to_runner(self):
        self.session.post.side_effect = InterruptedError("runner termination")
        with Notifier(WEBHOOK) as notifier, self.assertRaisesRegex(InterruptedError, "runner termination"):
            notifier.send("开始", "#FF00FF")
        self.session.post.assert_called_once()

    def test_interruption_during_response_close_propagates_to_runner(self):
        self.response.close.side_effect = InterruptedError("runner termination")
        with Notifier(WEBHOOK) as notifier, self.assertRaisesRegex(InterruptedError, "runner termination"):
            notifier.send("完成", "#228B22")
        self.response.close.assert_called_once_with()

    def test_interruption_during_session_close_propagates_to_runner(self):
        notifier = Notifier(WEBHOOK)
        self.assertTrue(notifier.send("完成", "#228B22"))
        self.session.close.side_effect = InterruptedError("runner termination")
        with self.assertRaisesRegex(InterruptedError, "runner termination"):
            notifier.close()
        self.session.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
