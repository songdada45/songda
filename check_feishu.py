"""飞书/飞书框架租户连通性自检：验证 API 域名、应用凭证、群 chat_id 是否可用。

用法：
    python check_feishu.py            # 只验证 token（不发消息）
    python check_feishu.py --send     # 额外发一条测试文本消息

环境变量：FEISHU_API_BASE / FEISHU_APP_ID / FEISHU_APP_SECRET / FEISHU_CHAT_ID
退出码：0 正常；2 token 获取失败；3 发消息失败
"""
import json
import os
import sys

import requests

API_BASE = os.environ.get("FEISHU_API_BASE", "https://open.feishu.cn").rstrip("/")
APP_ID = os.environ.get("FEISHU_APP_ID", "")
APP_SECRET = os.environ.get("FEISHU_APP_SECRET", "")
CHAT_ID = (os.environ.get("FEISHU_RECEIVE_ID")
           or os.environ.get("FEISHU_CHAT_ID", ""))
RECV_TYPE = os.environ.get("FEISHU_RECEIVE_ID_TYPE", "chat_id")


def mask(s, keep=6):
    return (s[:keep] + "***") if s and len(s) > keep else ("(空)" if not s else "***")


def main():
    send = "--send" in sys.argv
    list_chats = "--list-chats" in sys.argv
    print("=== 飞书投递自检 ===")
    print(f"API 域名 : {API_BASE}")
    print(f"App ID   : {mask(APP_ID, 8)}")
    print(f"App Secret: {'已配置' if APP_SECRET else '未配置'}")
    print(f"收件人    : {mask(CHAT_ID, 8)}（类型 {RECV_TYPE}）")
    if not (APP_ID and APP_SECRET and CHAT_ID):
        print("\n[×] 缺少必要环境变量（FEISHU_APP_ID / FEISHU_APP_SECRET / FEISHU_CHAT_ID）")
        return 2

    # 1) 取 token
    try:
        r = requests.post(f"{API_BASE}/open-apis/auth/v3/tenant_access_token/internal",
                          json={"app_id": APP_ID, "app_secret": APP_SECRET}, timeout=20)
        print(f"\n[1] 域名连通: HTTP {r.status_code}")
        d = r.json()
    except Exception as e:  # noqa: BLE001
        print(f"\n[×] 连不上 {API_BASE}：{e}")
        print("    → 说明 GitHub 运行环境到该域名不通（内网/白名单问题）")
        return 2

    if d.get("code") != 0:
        print(f"[×] token 获取失败 code={d.get('code')} msg={d.get('msg')}")
        print("    → 凭证不对、应用未开通，或该租户要求 IP 白名单")
        return 2
    at = d["tenant_access_token"]
    print(f"[1] token 获取成功（{at[:8]}…）")

    if list_chats:
        try:
            r = requests.get(f"{API_BASE}/open-apis/im/v1/chats",
                             headers={"Authorization": f"Bearer {at}"},
                             params={"page_size": 50}, timeout=20)
            d2 = r.json()
            if d2.get("code") != 0:
                print(f"\n[×] 获取群列表失败 code={d2.get('code')} msg={d2.get('msg')}")
                print("    → 需要应用开通 im:chat:readonly 权限；也可直接在群设置里复制群链接")
            else:
                items = (d2.get("data") or {}).get("items") or []
                print(f"\n[2] 机器人所在群（共 {len(items)} 个）：")
                for it in items:
                    print(f"    chat_id={it.get('chat_id')}  名称={it.get('name')}")
                print("    → 把要接收报告的群的 chat_id 填到 FEISHU_CHAT_ID")
        except Exception as e:  # noqa: BLE001
            print(f"\n[×] 获取群列表异常：{e}")
        return 0

    if not send:
        print("\n[2] 跳过发消息（加 --send 可发测试消息；加 --list-chats 可列出群）")
        return 0

    # 2) 发一条测试文本
    body = {"receive_id": CHAT_ID, "msg_type": "text",
            "content": json.dumps({"text": "【投递自检】能收到这条说明新租户通道正常。"},
                                  ensure_ascii=False)}
    try:
        r = requests.post(f"{API_BASE}/open-apis/im/v1/messages?receive_id_type={RECV_TYPE}",
                          headers={"Authorization": f"Bearer {at}"},
                          json=body, timeout=20)
        d = r.json()
    except Exception as e:  # noqa: BLE001
        print(f"\n[×] 发消息异常：{e}")
        return 3
    if d.get("code") != 0:
        print(f"\n[×] 发消息失败 code={d.get('code')} msg={d.get('msg')}")
        print("    → 常见原因：机器人没进这个群 / chat_id 不对 / 缺 im:message 权限")
        return 3
    print(f"\n[2] 发送成功 message_id={d.get('data', {}).get('message_id')}")
    print("    → 去国航之翼里确认是否收到")
    return 0


if __name__ == "__main__":
    sys.exit(main())
