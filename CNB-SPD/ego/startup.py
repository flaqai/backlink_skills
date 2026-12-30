"""Local startup checks only. No browser or Orca calls."""
import fcntl
import hashlib
import os
import re
import subprocess
from contextlib import ExitStack, contextmanager
from pathlib import Path

from instance import local_dir
from preparation import PreparationError
from runtime import read_json
from provision import all_profiles


def busy_profiles(config, *, own=None):
    """Older coordinators have no profile locks. Inspect only local run mappings."""
    if config.get("simulation"):
        return []
    try:
        commands = subprocess.check_output(
            ["ps","-U",str(os.getuid()),"-ww","-o","command="],text=True,timeout=4)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise PreparationError("无法核对本机正在使用的 Ego 档案") from None
    used = set()
    runs = set()
    for line in commands.splitlines():
        match = re.search(r"(?:^|[ /])ego/index\.py --run (/.+?) (?:coordinate|serve)(?: |$)",line)
        if match and "python" in line[:match.start()].lower():
            runs.add(Path(match[1]).resolve())
    for path in runs:
        if path == own:
            continue
        try:
            file = path/"data/local/config.json"
            if not file.is_file():
                continue
            other = read_json(file)
            if other.get("simulation"):
                continue
            used.update(v["profile_id"] for v in all_profiles(other).values())
        except (ValueError, OSError, KeyError, TypeError):
            raise PreparationError("存在无法核对档案的运行，请先查看该批状态") from None
    return [b for b, item in all_profiles(config).items() if item["profile_id"] in used]


@contextmanager
def reserve_profiles(campaign):
    config = campaign.config
    if config.get("simulation"):
        yield
        return
    with ExitStack() as stack:
        folder = local_dir()/"locks"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for ident in sorted(item["profile_id"] for item in all_profiles(config).values()):
            key = hashlib.sha256(ident.encode()).hexdigest()
            stream = stack.enter_context((folder/key).open("a"))
            try:
                fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                raise PreparationError("Ego 品牌档案已由其他批次占用") from None
        if busy_profiles(config, own=campaign.run.path):
            raise PreparationError("Ego 品牌档案已由其他批次占用")
        yield


def missing_fields(ready, files):
    fields = {"contact_email_configured":"联系邮箱","login_email_configured":"登录邮箱",
              "outreach_sender_configured":"发件身份", "phone_configured":"电话",
              "description_configured":"目标页简介","categories_configured":"分类"}
    if ready["registration_authorized"]:
        fields["registration_password_configured"] = "注册密码"
    return [label for key,label in fields.items() if not ready[key]] + [
        label for key,label in (("logo","品牌标志"),("screenshot","目标页截图")) if not files.get(key)]
