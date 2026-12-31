"""多账号选择完成后必须回到 authorize 起点继续授权。"""

import unittest
from unittest import mock

from platforms.chatgpt.protocol.auth_flow import AuthFlow


class ChooseAccountResumeTests(unittest.TestCase):
    def test_select_without_continue_url_resumes_authorize(self):
        flow = AuthFlow.__new__(AuthFlow)
        flow._oauth_auth_url = "https://auth.openai.com/oauth/authorize?client_id=codex"
        flow._common_headers = mock.Mock(return_value={})
        flow._trace_http = mock.Mock()
        flow.session = mock.Mock()
        flow.session.post.return_value = mock.Mock(
            status_code=200,
            headers={},
            text="",
        )
        flow.session.post.return_value.json.return_value = {}

        next_url = flow._choose_account_select(
            '<script>unified_sessions:[{"id":"us_abcdefghijklmnop"}]</script>',
            "https://auth.openai.com/choose-an-account",
        )

        self.assertEqual(
            next_url,
            "https://auth.openai.com/oauth/authorize?client_id=codex",
        )

    def test_select_with_continue_url_uses_it(self):
        flow = AuthFlow.__new__(AuthFlow)
        flow._oauth_auth_url = "https://auth.openai.com/oauth/authorize?client_id=codex"
        flow._common_headers = mock.Mock(return_value={})
        flow._trace_http = mock.Mock()
        flow.session = mock.Mock()
        flow.session.post.return_value = mock.Mock(
            status_code=200,
            headers={},
            text="",
        )
        flow.session.post.return_value.json.return_value = {
            "continue_url": "https://auth.openai.com/sign-in-with-chatgpt/codex/consent"
        }

        next_url = flow._choose_account_select(
            "us_abcdefghijklmnop",
            "https://auth.openai.com/choose-an-account",
        )

        self.assertEqual(
            next_url,
            "https://auth.openai.com/sign-in-with-chatgpt/codex/consent",
        )


if __name__ == "__main__":
    unittest.main()
