"""Start the HERMES feed and bot outside StarNet.

Task Scheduler owns the processes, so closing StarNet does not stop them.
A logon trigger starts them again after a reboot. If the task cannot be
registered, WMI starts them instead (survives closing StarNet, not a reboot).
Does not place trades. Does not start a second copy.
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
def python_exe():
    """Python on this PC. HERMES_PYTHON overrides it. No path from another machine."""
    override = os.environ.get("HERMES_PYTHON", "").strip().strip('"')
    if override and os.path.isfile(override):
        return override
    exe = getattr(sys, "executable", "") or ""
    if exe and os.path.isfile(exe) and os.path.basename(exe).lower() != "pythonw.exe":
        return exe
    local = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Python", "Python312", "python.exe")
    if os.path.isfile(local):
        return local
    if exe and os.path.isfile(exe):
        return exe
    return "python"


PY = python_exe()
FEED_VBS = os.path.join(ROOT, "hermes_live", "launch_feed_hidden.vbs")
BOT_VBS = os.path.join(ROOT, "launch_bot_hidden.vbs")
WSCRIPT = r"C:\Windows\System32\wscript.exe"
FEED_TASK = "HERMES Live Feed"
BOT_TASK = "HERMES Trading Bot"


CREATE_NO_WINDOW = 0x08000000


def run(args):
    cmd = list(args)
    base = os.path.basename(cmd[0]).lower() if cmd else ""
    if base in ("powershell", "powershell.exe", "pwsh", "pwsh.exe") and "-WindowStyle" not in cmd:
        cmd[1:1] = ["-WindowStyle", "Hidden"]
    print(">", " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
    text = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if text:
        print(text)
    return proc.returncode, text


def whoami():
    code, text = run(["whoami"])
    user = text.strip().splitlines()[-1].strip() if text else ""
    if code != 0 or "\\" not in user:
        user = os.environ.get("USERNAME", "")
    return user


def task_xml(vbs, description, user):
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>{description}</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>true</Hidden>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>6</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>999</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{WSCRIPT}</Command>
      <Arguments>//B //Nologo {vbs}</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def register(name, vbs, description, user):
    xml_path = os.path.join(ROOT, "hermes_live", name.replace(" ", "_") + ".xml")
    with open(xml_path, "w", encoding="utf-16") as handle:
        handle.write(task_xml(vbs, description, user))
    code, out = run(["schtasks", "/Create", "/TN", name, "/XML", xml_path, "/F"])
    if code == 0:
        return True
    # Simpler creator, still a logon task owned by Task Scheduler.
    code, out = run([
        "schtasks", "/Create", "/TN", name, "/SC", "ONLOGON",
        "/TR", f"{WSCRIPT} //B //Nologo {vbs}", "/F",
    ])
    return code == 0


def lift_limits(name):
    ps = (
        f"$t = Get-ScheduledTask -TaskName '{name}' -ErrorAction Stop; "
        "$t.Settings.ExecutionTimeLimit = 'PT0S'; "
        "$t.Settings.DisallowStartIfOnBatteries = $false; "
        "$t.Settings.StopIfGoingOnBatteries = $false; "
        "$t.Settings.RestartCount = 999; "
        "$t.Settings.RestartInterval = 'PT1M'; "
        "Set-ScheduledTask -InputObject $t | Out-Null; "
        "Write-Output 'LIMITS_OK'"
    )
    run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps])


def wmi_start(cwd, script, log_name):
    log_path = os.path.join(cwd, log_name)
    command = f'cmd /c ""{PY}" -u "{script}" >> "{log_path}" 2>&1"'
    ps = (
        "$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{"
        f"CommandLine='{command}'; CurrentDirectory='{cwd}'"
        "}; Write-Output ('WMI ' + $r.ReturnValue + ' ' + $r.ProcessId)"
    )
    code, out = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps])
    return code == 0 and "WMI 0 " in out


def bot_running():
    code, out = run([
        "powershell", "-NoProfile", "-NonInteractive", "-Command",
        "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*hermes.py*' } | Select-Object -First 1 -ExpandProperty ProcessId",
    ])
    return any(part.strip().isdigit() for part in out.split())


def stop_scripts(names):
    """End old feed/bot copies without opening a PowerShell window."""
    try:
        import psutil
    except ImportError:
        print("NO_PSUTIL")
        return []
    wanted = {name.lower() for name in names}
    stopped = []
    for proc in psutil.process_iter(["pid", "cmdline"]):
        if proc.info["pid"] == os.getpid():
            continue
        cmd = proc.info.get("cmdline") or []
        if any(os.path.basename(str(part)).lower() in wanted for part in cmd):
            try:
                proc.terminate()
                stopped.append(proc.info["pid"])
            except (psutil.Error, OSError):
                pass
    if stopped:
        time.sleep(1)
        for pid in stopped:
            if psutil.pid_exists(pid):
                try:
                    psutil.Process(pid).kill()
                except (psutil.Error, OSError):
                    pass
    return stopped


def port_open():
    try:
        with urllib.request.urlopen("http://127.0.0.1:8765/api/live", timeout=3) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
        return exc


def main():
    if "--restart" in sys.argv:
        print("Stopping old feed and bot...")
        print("STOPPED", stop_scripts(("hermes_feed.py", "hermes.py")))
        time.sleep(1)
    sys.path.insert(0, ROOT)
    from mt5_login import authorize
    print("Authorizing MT5...")
    if not authorize():
        print("MT5_NOT_AUTHORIZED")
        return 1
    if not os.path.isfile(PY):
        print("MISSING_PYTHON", PY)
        return 1
    for path in (FEED_VBS, BOT_VBS):
        if not os.path.isfile(path):
            print("MISSING", path)
            return 1

    user = whoami()
    print("USER", user)
    feed_task = register(
        FEED_TASK, FEED_VBS,
        "HERMES dashboard and live feed on port 8765. Independent of StarNet.",
        user,
    )
    bot_task = register(
        BOT_TASK, BOT_VBS,
        "HERMES trading bot. Independent of StarNet. Shares MT5 with the live feed.",
        user,
    )
    print("REGISTERED", feed_task, bot_task)

    already = port_open()
    feed_up = isinstance(already, dict)
    if feed_up:
        print("SKIP feed already listening")
    if feed_task and bot_task:
        lift_limits(FEED_TASK)
        lift_limits(BOT_TASK)
        if not feed_up:
            run(["schtasks", "/Run", "/TN", FEED_TASK])
        if not bot_running():
            run(["schtasks", "/Run", "/TN", BOT_TASK])
        else:
            print("SKIP bot already running")
        method = "task"
    else:
        print("TASK_REGISTER_FAILED falling back to WMI")
        ok_feed = True if feed_up else wmi_start(os.path.join(ROOT, "hermes_live"), "hermes_feed.py", "feed_stdout.log")
        ok_bot = True if bot_running() else wmi_start(ROOT, "hermes.py", "bot_stdout.log")
        print("WMI_START", ok_feed, ok_bot)
        if not ok_feed:
            return 1
        method = "wmi"

    last = "no response"
    body = None
    for _ in range(25):
        time.sleep(1)
        got = port_open()
        if isinstance(got, dict):
            body = got
            break
        last = str(got)
    if body is None:
        print("FEED_DOWN", last)
        return 2

    account = (body.get("account") or {})
    print("FEED_OK", "login", account.get("login"), "equity", account.get("equity"), "method", method)
    print("ANCESTORS")
    ps = (
        "$c = Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue | "
        "Select-Object -First 1; "
        "if (-not $c) { Write-Output 'NO_LISTENER'; exit 0 }; "
        "$pid0 = [int]$c.OwningProcess; $id = $pid0; "
        "while ($id -gt 0) { "
        "$p = Get-CimInstance Win32_Process -Filter \"ProcessId=$id\"; "
        "if (-not $p) { break }; "
        "Write-Output ($p.ProcessId.ToString() + ' ' + $p.Name + ' parent=' + $p.ParentProcessId); "
        "if ($p.ParentProcessId -eq $id) { break }; $id = [int]$p.ParentProcessId }"
    )
    run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps])
    return 0


if __name__ == "__main__":
    sys.exit(main())
