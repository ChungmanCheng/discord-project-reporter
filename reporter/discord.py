"""One bounded Discord request. No redirects, proxies, or automatic retries."""
import http.client
import json
import math
import re
import secrets

CHANNEL = re.compile(r"[1-9][0-9]{16,19}")
HOST = "discord.com"


def encode(content, nonce, image, reply_to=None, channel=None):
    payload = {"content": content, "allowed_mentions": {"parse": []},
               "nonce": nonce, "enforce_nonce": True, "flags": 4}
    if reply_to is not None:
        if not CHANNEL.fullmatch(reply_to) or not CHANNEL.fullmatch(channel or ""):
            raise ValueError("invalid reply reference")
        payload["message_reference"] = {"message_id": reply_to, "channel_id": channel, "fail_if_not_exists": True}
        payload["allowed_mentions"]["replied_user"] = False
    if image is None:
        return "application/json", json.dumps(payload).encode()
    payload["attachments"] = [{"id": 0, "filename": "report.png"}]
    boundary = secrets.token_hex(24)
    start = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="payload_json"\r\n'
        f'Content-Type: application/json\r\n\r\n{json.dumps(payload)}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="files[0]"; '
        'filename="report.png"\r\nContent-Type: image/png\r\n\r\n'
    )
    data = start.encode() + image + f"\r\n--{boundary}--\r\n".encode()
    return f"multipart/form-data; boundary={boundary}", data


def retry_delay(header, body):
    waits = []
    try:
        value = json.loads(body)
    except (ValueError, UnicodeError):
        value = {}
    for raw in (header, value.get("retry_after") if isinstance(value, dict) else None):
        try:
            seconds = float(raw)
        except (ValueError, TypeError, OverflowError):
            continue
        if math.isfinite(seconds) and 0 <= seconds <= 10**9:
            waits.append(seconds)
    return max(1, math.ceil(max(waits, default=60)))


def send(channel, content, nonce, image, token, reply_to=None, *, verify_image=False):
    if not CHANNEL.fullmatch(channel) or not token or token in content:
        return "blocked", None
    mime, data = encode(content, nonce, image, reply_to, channel)
    headers = {"Authorization": "Bot " + token, "Content-Type": mime,
               "User-Agent": "DiscordBot (https://docs.discord.com/developers/resources/message, 0.1.0)"}
    conn = http.client.HTTPSConnection(HOST, timeout=10)
    try:
        conn.request("POST", f"/api/v10/channels/{channel}/messages", data, headers)
        response = conn.getresponse()
        body = response.read(65536)
        if response.status == 429:
            return "limited", retry_delay(response.getheader("Retry-After"), body)
        if 400 <= response.status < 500 and response.status != 408:
            return "rejected", None
        if response.status == 200:
            receipt = json.loads(body)
            if (isinstance(receipt, dict) and receipt.get("channel_id") == channel
                    and isinstance(receipt.get("id"), str) and CHANNEL.fullmatch(receipt["id"])
                    and (reply_to is None or receipt.get("message_reference", {}).get("message_id") == reply_to)):
                if verify_image:
                    files = receipt.get("attachments")
                    if (not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], dict)
                            or files[0].get("size") != len(image) or files[0].get("filename") != "report.png"):
                        return "uncertain", None
                return "sent", receipt["id"]
        return "uncertain", None
    finally:
        conn.close()
