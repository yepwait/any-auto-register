import unittest
from unittest import mock

from core.base_mailbox import MailboxAccount
from core.base_platform import Account, AccountStatus, RegisterConfig
from platforms.chatgpt.plugin import ChatGPTPlatform
from platforms.chatgpt.registration_engine import RegistrationResult
from services.chatgpt_account_purpose import WEB_POOL_PURPOSE


class _StubMailbox:
    def __init__(self, email="demo@example.com"):
        self.account = MailboxAccount(email=email, account_id="stub-mailbox")
        self.requeued = []

    def get_email(self):
        return self.account

    def wait_for_code(self, *args, **kwargs):
        return "123456"

    def requeue_account(self, account):
        self.requeued.append(account)


class _RecordingAdapter:
    """记录 plugin 传下来的注册上下文，并返回一个可控结果。"""

    def __init__(self, result=None):
        self.context = None
        self.build_account_args = None
        self._result = result or RegistrationResult(
            success=True,
            email="demo@example.com",
            password="pw-from-engine",
            access_token="at-demo",
        )

    def run(self, context):
        self.context = context
        return self._result

    def build_account(self, result, fallback_password):
        self.build_account_args = (result, fallback_password)
        return "account-sentinel"


class ChatGPTPluginTests(unittest.TestCase):
    def _register(self, platform, adapter):
        with mock.patch(
            "platforms.chatgpt.plugin.build_chatgpt_registration_mode_adapter",
            return_value=adapter,
        ):
            return platform.register()

    def test_register_passes_mailbox_and_runtime_context_to_adapter(self):
        mailbox = _StubMailbox()
        platform = ChatGPTPlatform(
            config=RegisterConfig(
                proxy="http://127.0.0.1:7890",
                extra={
                    "chatgpt_registration_mode": "refresh_token",
                    "mailbox_otp_timeout_seconds": 90,
                },
            ),
            mailbox=mailbox,
        )
        adapter = _RecordingAdapter()

        account = self._register(platform, adapter)

        self.assertEqual(account, "account-sentinel")
        context = adapter.context
        self.assertIs(context.mailbox, mailbox)
        self.assertEqual(context.mailbox_kind, "mailbox")
        self.assertEqual(context.proxy_url, "http://127.0.0.1:7890")
        self.assertEqual(context.extra_config["mailbox_otp_timeout_seconds"], 90)

    def test_register_generates_password_when_not_supplied(self):
        adapter = _RecordingAdapter()
        platform = ChatGPTPlatform(config=RegisterConfig(), mailbox=_StubMailbox())

        self._register(platform, adapter)

        generated = adapter.context.password
        self.assertTrue(generated)
        self.assertGreaterEqual(len(generated), 16)
        # 生成的密码同时作为兜底密码传给 build_account
        self.assertEqual(adapter.build_account_args[1], generated)

    def test_register_keeps_caller_supplied_credentials(self):
        adapter = _RecordingAdapter()
        platform = ChatGPTPlatform(config=RegisterConfig(), mailbox=_StubMailbox())

        with mock.patch(
            "platforms.chatgpt.plugin.build_chatgpt_registration_mode_adapter",
            return_value=adapter,
        ):
            platform.register(email="fixed@example.com", password="fixed-pw")

        self.assertEqual(adapter.context.email, "fixed@example.com")
        self.assertEqual(adapter.context.password, "fixed-pw")

    def test_register_falls_back_to_tempmail_when_no_mailbox_bound(self):
        adapter = _RecordingAdapter()
        platform = ChatGPTPlatform(config=RegisterConfig(proxy="http://proxy:1"))
        sentinel_control = object()
        platform._task_control = sentinel_control

        tempmail = mock.Mock()
        with mock.patch("core.base_mailbox.TempMailLolMailbox", return_value=tempmail):
            self._register(platform, adapter)

        self.assertIs(adapter.context.mailbox, tempmail)
        self.assertEqual(adapter.context.mailbox_kind, "tempmail_lol")
        self.assertIs(tempmail._task_control, sentinel_control)

    def test_register_raises_with_engine_error_message(self):
        mailbox = _StubMailbox()
        adapter = _RecordingAdapter(
            RegistrationResult(success=False, error_message="邮箱未取到验证码")
        )
        platform = ChatGPTPlatform(config=RegisterConfig(), mailbox=mailbox)

        with self.assertRaises(RuntimeError) as ctx:
            self._register(platform, adapter)

        self.assertIn("邮箱未取到验证码", str(ctx.exception))
        # 邮箱归还由任务运行时统一处理，插件不得私自回收
        self.assertEqual(mailbox.requeued, [])

    def test_register_builds_account_through_adapter(self):
        platform = ChatGPTPlatform(
            config=RegisterConfig(extra={"chatgpt_registration_mode": "access_token_only"}),
            mailbox=_StubMailbox(),
        )
        result = RegistrationResult(
            success=True,
            email="demo@example.com",
            password="pw-from-engine",
            access_token="at-demo",
        )

        with mock.patch(
            "platforms.chatgpt.chatgpt_registration_mode_adapter.ChatGPTRegistrationEngine"
        ) as engine_cls:
            engine_cls.return_value.run.return_value = result
            account = platform.register()

        self.assertEqual(account.platform, "chatgpt")
        self.assertEqual(account.email, "demo@example.com")
        self.assertEqual(account.password, "pw-from-engine")
        self.assertEqual(account.token, "at-demo")
        self.assertEqual(account.status, AccountStatus.REGISTERED)
        self.assertEqual(
            account.extra["chatgpt_registration_mode"], "access_token_only"
        )


class ChatGPTWebPoolUploadGuardTests(unittest.TestCase):
    def _web_account(self, **extra):
        return Account(
            platform="chatgpt",
            email="web@example.com",
            password="pw",
            token="web-at",
            extra={
                "account_purpose": WEB_POOL_PURPOSE,
                "chatgpt_web_only": True,
                **extra,
            },
        )

    def _platform(self):
        return ChatGPTPlatform(config=RegisterConfig())

    def test_sub2api_requires_refresh_token_for_web_pool_account(self):
        with mock.patch(
            "platforms.chatgpt.sub2api_upload.upload_to_sub2api"
        ) as upload:
            result = self._platform().execute_action(
                "upload_sub2api", self._web_account(), {}
            )

        self.assertFalse(result["ok"])
        self.assertIn("refresh_token", result["error"])
        upload.assert_not_called()

    def test_sub2api_allowed_after_refresh_token_backfill(self):
        with mock.patch(
            "platforms.chatgpt.sub2api_upload.upload_to_sub2api",
            return_value=(True, "上传成功"),
        ) as upload:
            result = self._platform().execute_action(
                "upload_sub2api", self._web_account(refresh_token="rt"), {}
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["data"], "上传成功")
        upload.assert_called_once()

    def test_cpa_still_blocked_for_web_pool_account_even_with_rt(self):
        with mock.patch(
            "platforms.chatgpt.cpa_upload.upload_to_cpa"
        ) as upload:
            result = self._platform().execute_action(
                "upload_cpa", self._web_account(refresh_token="rt"), {}
            )

        self.assertFalse(result["ok"])
        self.assertIn("CPA", result["error"])
        upload.assert_not_called()

    def test_probe_local_status_persists_refreshed_credentials(self):
        account = Account(
            platform="chatgpt",
            email="demo@example.com",
            password="pw",
            token="old-at",
            extra={"access_token": "old-at", "refresh_token": "old-rt"},
        )

        def fake_probe(source, proxy=None):
            source.access_token = "new-at"
            source.refresh_token = "new-rt"
            source.extra["access_token"] = "new-at"
            source.extra["refresh_token"] = "new-rt"
            return {
                "auth": {"state": "access_token_valid", "http_status": 200},
                "subscription": {"plan": "team"},
                "codex": {"state": "usable", "http_status": 200},
            }

        with mock.patch(
            "platforms.chatgpt.status_probe.probe_local_chatgpt_status",
            side_effect=fake_probe,
        ):
            result = self._platform().execute_action(
                "probe_local_status", account, {}
            )

        patch = result["account_extra_patch"]
        self.assertEqual(patch["access_token"], "new-at")
        self.assertEqual(patch["refresh_token"], "new-rt")
        self.assertIn("chatgpt_local", patch)


if __name__ == "__main__":
    unittest.main()
