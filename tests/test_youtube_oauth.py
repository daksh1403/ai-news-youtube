import sys
from unittest.mock import Mock, patch

from scripts import auth_youtube
from agents.tools.youtube_api import _safe_error


def test_oauth_check_cli_accepts_valid_credentials():
    uploader = Mock()
    uploader.check_authentication.return_value = {"status": "valid"}
    with patch.object(sys, "argv", ["auth_youtube.py", "--check"]), patch(
        "agents.tools.youtube_api.YouTubeUploader", return_value=uploader
    ), patch("builtins.print") as print_mock:
        auth_youtube.main()

    uploader.check_authentication.assert_called_once_with()
    print_mock.assert_called_once_with("YouTube OAuth credential refresh passed")


def test_invalid_grant_error_does_not_include_response_content():
    error = Exception(400, {"error": "invalid_grant", "error_description": "sensitive response"})

    message = _safe_error(error)

    assert "invalid_grant" in message
    assert "sensitive response" not in message
