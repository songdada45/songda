"""飞书系「自定义机器人 Webhook」投递：不需要 App ID / Secret。

支持：
  FEISHU_WEBHOOK_URL     群自定义机器人地址（必需）
  FEISHU_WEBHOOK_SECRET  开启「签名校验」时填，用于 HMAC-SHA256 签名
  FEISHU_CHART_URL       图表公网地址（可选，附在消息里）

用法：python send_webhook.py            发今天的报告文字
      python send_webhook.py --test     只发一条测试消息
"""
import base64
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.request

WEBHOOK = os.environ.get("FEISHU_WEBHOOK_URL", "").strip()
SECRET = os.environ.get("FEISHU_WEBHOOK_SECRET", "").strip()
CHART_URL = os.environ.get("FEISHU_CHART_URL", "").strip()
CAPTION = os.path.join(".daily_digest", "caption.txt")


def sign(secret: str) -> dict:
    """飞书自定义机器人签名：timestamp + "\n" + secret 作为 HMAC key，空串做消息。"""
    ts = str(int(time.time()))
    key = f"{ts}\n{secret}".encode("utf-8")
    digest = hmac.new(key, b"", digestmod=hashlib.sha256).digest()
    return {"timestamp": ts, "sign": base64.b64encode(digest).decode("utf-8")}


def post(payload: dict) -> dict:
    if SECRET:
        payload.update(sign(SECRET))
    req = urllib.request.Request(
        WEBHOOK, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode() or "{}")


def main():
    test = "--test" in sys.argv
    if not WEBHOOK:
        print("[webhook] 未配置 FEISHU_WEBHOOK_URL")
        return 2

    if test:
        text = "【投递自检】自定义机器人通道正常，之后每天收盘后发到这里。"
    else:
        if os.path.exists(CAPTION):
            lines = [x.strip() for x in open(CAPTION, encoding="utf-8").read().splitlines() if x.strip()]
        else:
            lines = ["（今日报告未生成）"]
        text = "\n".join(lines)
        if CHART_URL:
            text += f"\n\n图表：{CHART_URL}"

    st, res = 0, {}
    try:
        res = post({"msg_type": "text", "content": {"text": text}})
    except Exception as e:  # noqa: BLE001
        print(f"[webhook] 发送异常：{e}")
        return 3

    code = res.get("code", res.get("StatusCode"))
    if code in (0, None) and (res.get("StatusMessage") in (None, "success") or res.get("code") == 0):
        print(f"[webhook] 发送成功：{text.splitlines()[0][:40]}")
        return 0
    print(f"[webhook] 发送失败：{res}")
    return 3


if __name__ == "__main__":
    sys.exit(main())
