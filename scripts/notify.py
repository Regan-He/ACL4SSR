"""Best-effort enterprise WeChat notifications for the rule updater."""

import re
import sys
from datetime import datetime

import requests

_WEBHOOK_URL = re.compile(
    r"https://qyapi\.weixin\.qq\.com/cgi-bin/webhook/send\?key=[0-9a-fA-F-]+"
)
_REPOSITORY = "Regan-He/ACL4SSR"


def _color_line(text, color, *, bold=False):
    marker = "**" if bold else ""
    return f'> {marker}<font color="{color}">{text}</font>{marker}'


class Notifier:
    """Reuse one HTTP session without allowing notification failure to stop updates."""

    def __init__(self, webhook_url: str):
        self._webhook_url = webhook_url
        self._session = None

    def send(self, message: str, color: str, files=()) -> bool:
        if not self._webhook_url:
            return True
        if not isinstance(self._webhook_url, str) or not _WEBHOOK_URL.fullmatch(self._webhook_url):
            print("通知 URL 格式不正确，跳过通知。", file=sys.stderr)
            return False

        response = None
        try:
            blocks = [
                f"[{_REPOSITORY}](https://github.com/{_REPOSITORY})",
                _color_line(message, color, bold=True),
            ]
            file_lines = [_color_line(f"{number}. {path}", "#DB7093")
                          for number, path in enumerate(files, 1)]
            if file_lines:
                blocks.append("\n".join(file_lines))
            blocks.append(_color_line(f"操作时间：{datetime.now():%Y-%m-%d %H:%M:%S}", "#6A5ACD"))
            payload = {"msgtype": "markdown", "markdown": {"content": "\n\n".join(blocks)}}
            if self._session is None:
                # Session defaults retain environment proxies and disable request retries.
                self._session = requests.Session()
            response = self._session.post(
                self._webhook_url, json=payload, timeout=(10, 20), allow_redirects=False
            )
            response.raise_for_status()
            if not 200 <= response.status_code < 300:
                print("发送通知失败（HTTP 状态异常），规则更新继续。", file=sys.stderr)
                return False
            result = response.json()
            if not isinstance(result, dict) or type(result.get("errcode")) is not int:
                print("发送通知失败（响应格式异常），规则更新继续。", file=sys.stderr)
                return False
            if result["errcode"] != 0:
                print("发送通知失败（企业微信返回错误），规则更新继续。", file=sys.stderr)
                return False
            return True
        except InterruptedError:
            # The runner uses InterruptedError to unwind on SIGTERM/SIGINT.
            raise
        # Notification failures are non-fatal by design.
        except Exception as error:  # noqa: BLE001
            # Exception messages and remote response bodies can contain the secret URL.
            print(f"发送通知失败（{type(error).__name__}），规则更新继续。", file=sys.stderr)
            return False
        finally:
            if response is not None:
                try:
                    response.close()
                except InterruptedError:
                    raise
                except Exception:  # noqa: BLE001
                    print("关闭通知响应失败，规则更新继续。", file=sys.stderr)

    def close(self):
        session, self._session = self._session, None
        if session is not None:
            try:
                session.close()
            except InterruptedError:
                raise
            except Exception:  # noqa: BLE001
                print("关闭通知连接失败，规则更新继续。", file=sys.stderr)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
