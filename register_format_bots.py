"""Interactive Mac credential setup for the two public channels. No test posts."""
import getpass
import json
import os
from pathlib import Path
import plistlib
import re
import ssl
import sys
import tempfile
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from watcher import Config


def run():
    if not sys.stdin.isatty():
        raise ValueError("Run interactively")
    os.umask(0o077)
    root = Path.home()/"Library/Application Support/YongamBot/config"
    job = plistlib.loads((Path.home()/"Library/LaunchAgents/com.local.cgv-odyssey-telegram-watcher.plist").read_bytes())
    for k in ("TELEGRAM_OPENING_CHANNEL_ID","FORMAT_CHANNEL_MODE","TELEGRAM_4DX_CHANNEL_ID","TELEGRAM_SCREENX_CHANNEL_ID"):
        os.environ[k] = job["EnvironmentVariables"][k]
    cfg = Config.from_env_file(root/".env")
    if cfg.format_channel_mode != "dedicated" or not root.is_dir():
        raise ValueError("Configuration not enabled")
    def call(token, method, **params):
        req = Request("https://api.telegram.org/bot"+token+"/"+method, data=json.dumps(params).encode(),
                      headers={"Content-Type":"application/json"})
        with urlopen(req, timeout=10, context=ssl.create_default_context()) as r:
            result = json.load(r)
        if not result.get("ok"):
            raise ValueError("Telegram declined")
        return result["result"]
    stored = {}
    ids = {cfg.telegram_bot_token.split(":")[0]}
    for kind, handle, expected in (("4DX","cgv4dx",cfg.channel_4dx),("SCREENX","cgvscreenx",cfg.channel_screenx)):
        token = getpass.getpass(f"@{handle} 발송 전용 봇 토큰 (화면에 표시되지 않음): ").strip()
        ident = token.split(":")[0]
        if not re.fullmatch(r"[1-9]\d*:[\w-]{20,}",token,re.ASCII) or ident in ids:
            raise ValueError("Use distinct bot tokens")
        me = call(token,"getMe")
        ch = call(token,"getChat",chat_id="@"+handle)
        if not (me.get("is_bot") and str(me["id"])==ident and ch["type"]=="channel"
                and ch.get("username","").lower()==handle and str(ch["id"])==expected):
            raise ValueError("Channel identity mismatch")
        rights = call(token,"getChatMember",chat_id=ch["id"],user_id=me["id"])
        if rights["status"]!="administrator" or rights.get("can_post_messages") is not True:
            raise ValueError("No post permission")
        print(f"@{me['username']} → @{handle} 게시 권한 확인")
        ids.add(ident)
        stored[kind] = {"channel_id":expected,"token":token}
    path = root/"format-channel-bots.json"
    fd,tmp = tempfile.mkstemp(dir=root,prefix=".format-bots-")
    try:
        with os.fdopen(fd,"w") as out:
            json.dump(stored,out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp,path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    print("등록 완료. IMAX 봇 재시작 없이 다음 시간표부터 신규 회차를 각 채널로 보냅니다.")


if __name__=="__main__":
    try:
        run()
    except (KeyboardInterrupt, Exception) as exc:
        print("등록하지 않았습니다. 두 전용 봇의 토큰과 해당 채널의 관리자·메시지 게시 권한을 확인하세요.",
              f"(HTTP {exc.code})" if isinstance(exc,HTTPError) else "",file=sys.stderr)
        sys.exit(1)
