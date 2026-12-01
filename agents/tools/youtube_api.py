import os
import json
import logging
import time
from pathlib import Path

logger = logging.getLogger(__name__)


def _safe_error(error: Exception) -> str:
    """Report safe error metadata without URLs or response bodies."""
    error_code = getattr(error, "error", "")
    if not error_code and len(getattr(error, "args", ())) > 1 and isinstance(error.args[1], dict):
        error_code = error.args[1].get("error")
    if error_code == "invalid_grant":
        return "OAuth refresh token was rejected (invalid_grant). Reauthorize the YouTube account."
    status = getattr(error, "status_code", None)
    return f"{type(error).__name__}" + (f" (HTTP {status})" if status else "")


class YouTubeUploader:
    SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
    TOKEN_PATH = Path(__file__).resolve().parent.parent.parent / "config" / "youtube_token.json"
    CLIENT_SECRETS_PATH = Path(__file__).resolve().parent.parent.parent / "config" / "client_secrets.json"

    def __init__(self, force_refresh=False):
        self.youtube = None
        self._credentials = None
        self._authenticate(force_refresh=force_refresh)

    def _authenticate(self, force_refresh=False):
        try:
            from google.oauth2.credentials import Credentials
            from google.auth.transport.requests import Request
            from googleapiclient.discovery import build
        except ImportError:
            logger.error("google-api-python-client not installed")
            return

        creds = None

        # CI secrets are the authoritative credential source for unattended runs.
        refresh_token = os.getenv("YOUTUBE_REFRESH_TOKEN", "")
        client_id = os.getenv("YOUTUBE_CLIENT_ID", "")
        client_secret = os.getenv("YOUTUBE_CLIENT_SECRET", "")
        if refresh_token and client_id and client_secret:
            try:
                creds = Credentials(
                    token=None,
                    refresh_token=refresh_token,
                    token_uri="https://oauth2.googleapis.com/token",
                    client_id=client_id,
                    client_secret=client_secret,
                    scopes=self.SCOPES,
                )
                logger.info("Loaded YouTube credentials from environment variables")
            except Exception as e:
                logger.error("Failed to build YouTube credentials: %s", _safe_error(e))

        # Fall back to a local token only when environment credentials are absent.
        if creds is None and self.TOKEN_PATH.exists():
            try:
                with open(self.TOKEN_PATH, "r") as f:
                    token_data = json.load(f)
                creds = Credentials.from_authorized_user_info(token_data, self.SCOPES)
            except Exception as e:
                logger.error("Failed to load YouTube token file: %s", _safe_error(e))
                creds = None

        if not creds:
            logger.warning("No YouTube credentials found (no token file or env vars). Upload disabled.")
            return

        # Refresh if expired or has no token
        from_environment = bool(refresh_token and client_id and client_secret)
        if creds:
            self._credentials = creds
            if force_refresh or not creds.valid:
                if force_refresh or creds.expired or creds.token is None:
                    try:
                        creds.refresh(Request())
                        logger.info("YouTube token refreshed successfully")
                    except Exception as e:
                        logger.error("YouTube token refresh failed: %s", _safe_error(e))
                        creds = None
                        self._credentials = None

        # CI credentials stay in the secret store and never create workspace token files.
        if creds and not from_environment:
            try:
                self.TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
                token_data = {
                    "token": creds.token,
                    "refresh_token": creds.refresh_token,
                    "token_uri": creds.token_uri,
                    "client_id": creds.client_id,
                    "client_secret": creds.client_secret,
                    "scopes": list(creds.scopes) if creds.scopes else self.SCOPES,
                    "expiry": creds.expiry.isoformat() if creds.expiry else None,
                }
                with open(self.TOKEN_PATH, "w") as f:
                    json.dump(token_data, f)
                self.TOKEN_PATH.chmod(0o600)
            except Exception as e:
                logger.warning("Failed to save refreshed YouTube token: %s", _safe_error(e))

        if creds:
            try:
                self.youtube = build("youtube", "v3", credentials=creds)
            except Exception as e:
                logger.error("Failed to build YouTube service: %s", _safe_error(e))

    def check_authentication(self) -> dict:
        """Verify OAuth refresh and upload scope without writing to YouTube."""
        if not self._credentials or not self.youtube:
            return {"error": "YouTube OAuth credentials could not be loaded or refreshed"}
        granted_scopes = getattr(self._credentials, "granted_scopes", None)
        if granted_scopes and not any(scope in granted_scopes for scope in self.SCOPES + ["https://www.googleapis.com/auth/youtube"]):
            return {"error": "OAuth grant does not include YouTube upload access"}
        return {"status": "valid"}

    def upload(
        self,
        video_path: str,
        title: str,
        description: str,
        tags: list = None,
        category_id: str = "28",
        thumbnail_path: str = None,
        privacy_status: str = "public",
    ) -> dict:
        if not self.youtube:
            return {"error": "YouTube API not authenticated"}

        if not Path(video_path).exists():
            return {"error": f"Video file not found: {video_path}"}

        body = {
            "snippet": {
                "title": title[:100],
                "description": description[:5000],
                "tags": tags or [],
                "categoryId": category_id,
            },
            "status": {
                "privacyStatus": privacy_status,
                "selfDeclaredMadeForKids": False,
            },
        }

        try:
            from googleapiclient.http import MediaFileUpload

            media = MediaFileUpload(
                video_path,
                mimetype="video/mp4",
                resumable=True,
                chunksize=1024 * 1024 * 10,
            )

            request = self.youtube.videos().insert(
                part="snippet,status",
                body=body,
                media_body=media,
            )

            response = None
            failures = 0
            while response is None:
                try:
                    status, response = request.next_chunk()
                    failures = 0
                    if status:
                        logger.info("Upload %s%%", int(status.progress() * 100))
                except Exception as error:
                    status_code = getattr(error, "status_code", None)
                    if status_code not in (429, 500, 502, 503, 504) or failures == 3:
                        raise
                    time.sleep(2 ** failures)
                    failures += 1

            video_id = response["id"]

            if thumbnail_path and Path(thumbnail_path).exists():
                self._set_thumbnail(video_id, thumbnail_path)

            return {
                "id": video_id,
                "url": f"https://youtube.com/watch?v={video_id}",
                "status": "uploaded",
            }

        except Exception as e:
            logger.error("Upload failed: %s", _safe_error(e))
            return {"error": _safe_error(e)}

    def _set_thumbnail(self, video_id: str, thumbnail_path: str):
        try:
            from googleapiclient.http import MediaFileUpload
            self.youtube.thumbnails().set(
                videoId=video_id,
                media_body=MediaFileUpload(thumbnail_path, mimetype="image/jpeg"),
            ).execute()
        except Exception as e:
            logger.error(f"Thumbnail error: {e}")

    def get_analytics(self, video_id: str) -> dict:
        if not self.youtube:
            return {}

        try:
            response = self.youtube.videos().list(
                part="statistics",
                id=video_id,
            ).execute()

            if response["items"]:
                stats = response["items"][0]["statistics"]
                return {
                    "views": int(stats.get("viewCount", 0)),
                    "likes": int(stats.get("likeCount", 0)),
                    "comments": int(stats.get("commentCount", 0)),
                }
        except Exception as e:
            logger.error(f"Analytics error: {e}")

        return {}
