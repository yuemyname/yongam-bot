"""Update the existing YongamBot LaunchAgent and monitor its operator-only seat alerts."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

from prepare_mac import LABEL


RUNTIME_FILES = ("service_entry.py", "watcher.py", "movie_features.py", "cgv_header_probe.py",
                 "cgv_wire_trace.py", "cgv_public_matrix.py")
MODE_MARKER = "운영자 개인 취소표 감지 활성"
REPORT_PATTERNS = (
    r"조회 완료: 성공 \d+일, 오류 \d+일",
    r"좌석 상세 요청 \d+건",
    r"좌석 API HTTP (?:403|429): 좌석 조회·새 좌석 알림만 \d+초 대기",
    r"운영자 개인 취소표 Telegram 전송 성공",
    r"운영자 좌석 상세 응답: (?:좌석표 확인|좌석표 불완전)",
    r"CGV HTTP (?:403|429)",
)


def read_job(target):
    result = subprocess.run(["launchctl", "print", target], capture_output=True, text=True)
    if result.returncode:
        return False, None
    match = re.search(r"^\s*pid = (\d+)\s*$", result.stdout, re.M)
    return True, int(match[1]) if match else None


def unload(target):
    subprocess.run(["launchctl", "bootout", target], check=True)
    for _ in range(60):
        if not read_job(target)[0]:
            return
        time.sleep(0.5)
    raise RuntimeError("LaunchAgent 종료를 확인하지 못했습니다.")


def replace_plist(path, contents):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        staged.write(contents)
        staged.flush()
        os.fsync(staged.fileno())
    os.replace(staged.name, path)


def new_log_lines(log, cursor):
    try:
        with log.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            inode, offset = cursor
            if inode == stat.st_ino and offset <= stat.st_size:
                stream.seek(offset)
            data = stream.read()
            end = data.rfind(b"\n") + 1
            return data[:end].decode("utf-8", "replace").splitlines(), (stat.st_ino, stream.tell() - len(data) + end)
    except FileNotFoundError:
        return [], (None, 0)


def report(lines):
    for line in lines:
        matches = [m.group() for pattern in REPORT_PATTERNS if (m := re.search(pattern, line))]
        if matches:
            print(f"{time.strftime('%H:%M:%S')}  " + " · ".join(matches), flush=True)


def deploy():
    os.umask(0o077)
    repo = Path(__file__).resolve().parent
    root = Path.home() / "Library/Application Support/YongamBot"
    plist = Path.home() / f"Library/LaunchAgents/{LABEL}.plist"
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{LABEL}"
    original = plist.read_bytes()
    job = plistlib.loads(original)
    args = job["ProgramArguments"]
    index = next(i for i, arg in enumerate(args) if Path(arg).name in {"service_entry.py", "watcher.py"})
    old_script = Path(args[index])
    old_cwd = Path(job["WorkingDirectory"])
    old_env = job.get("EnvironmentVariables", {})
    if (job.get("Label") != LABEL or index == 0 or not old_script.is_absolute()
            or old_env.get("BOT_RUNTIME_ROLE", "bot") != "bot" or not read_job(target)[0]):
        raise RuntimeError("실행 중인 용아맥 봇 LaunchAgent 설정을 확인할 수 없습니다.")
    env_path = (old_cwd / args[args.index("--env-file") + 1] if "--env-file" in args
                else old_script.parent / ".env").resolve()
    if not env_path.is_file():
        raise RuntimeError("기존 봇의 설정 파일을 찾지 못했습니다.")
    release_dir = root / "releases"
    release_dir.mkdir(parents=True, exist_ok=True)
    release = Path(tempfile.mkdtemp(prefix="operator-seats-", dir=release_dir))
    for name in RUNTIME_FILES:
        shutil.copyfile(repo / name, release / name)

    variables = dict(old_env, OPEN_ONLY_MODE="false", OPERATOR_SEAT_ALERTS="true", OPERATOR_DUNE_SWEET="false")
    # Run the new code with the installed agent's Python. Only paths leave this process.
    check = """
import json, sys
from pathlib import Path
from watcher import Config
c = Config.from_env_file(Path(sys.argv[1]))
if not (c.operator_seat_alerts and not c.open_only_mode and not c.private_dune_sweet and c.site_no == "0013"):
    sys.exit(2)
print(json.dumps([str(c.state_file), str(c.log_file)]))
"""
    result = subprocess.run([args[index - 1], "-c", check, str(env_path)], cwd=release,
                            env=dict(os.environ, **variables), capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError("기동 전 설정 검증 실패. 개인 운영자 채팅 ID와 용산 극장 설정을 확인하세요.")
    state, log = map(Path, json.loads(result.stdout))
    if not state.is_file():
        raise RuntimeError("기존 구독 상태 파일을 찾지 못했습니다.")
    if "--env-file" not in args:
        args.extend(["--env-file", str(env_path)])
    else:
        args[args.index("--env-file") + 1] = str(env_path)
    args[index] = str(release / old_script.name)
    # Retain the old working directory for relative paths in the installed job.
    job["EnvironmentVariables"] = variables
    updated = plistlib.dumps(job)
    backup = release / "previous.plist"
    backup.write_bytes(original)
    print(f"이전 LaunchAgent 설정 백업: {backup}", flush=True)
    try:
        unload(target)
        replace_plist(plist, updated)
        stat = log.stat() if log.exists() else None
        cursor = (stat.st_ino, stat.st_size) if stat else (None, 0)
        subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)
        deadline = time.monotonic() + 90
        seen_mode = False
        while time.monotonic() < deadline:
            lines, cursor = new_log_lines(log, cursor)
            seen_mode |= any(MODE_MARKER in line for line in lines)
            report(lines)
            _, pid = read_job(target)
            if seen_mode and pid:
                break
            time.sleep(1)
        else:
            raise RuntimeError("90초 안에 새 운영자 전용 모드 기동을 확인하지 못했습니다.")
    except BaseException:
        if plist.read_bytes() != original:
            if read_job(target)[0]:
                unload(target)
            replace_plist(plist, original)
        if not read_job(target)[0]:
            subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)
        print("기존 LaunchAgent 설정으로 돌아갔습니다.", flush=True)
        raise
    print(f"운영자 전용 모드 기동 확인 (PID {pid}). 아래에는 새 로그만 표시됩니다. Ctrl-C로 모니터링을 종료하세요.", flush=True)
    return target, pid, log, cursor


def main():
    if sys.platform != "darwin":
        raise SystemExit("봇이 실행 중인 Mac의 로그인 계정에서 실행하세요.")
    root = Path.home() / "Library/Application Support/YongamBot"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / "update.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        target, pid, log, cursor = deploy()
    try:
        while True:
            lines, cursor = new_log_lines(log, cursor)
            report(lines)
            if read_job(target)[1] != pid:
                raise RuntimeError("감시 중 봇 프로세스가 종료되거나 재시작됐습니다.")
            time.sleep(2)
    except KeyboardInterrupt:
        print("모니터링을 종료했습니다. 봇은 LaunchAgent에서 계속 실행됩니다.")


if __name__ == "__main__":
    main()
