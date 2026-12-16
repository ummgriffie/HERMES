"""Start the HERMES feed and bot outside StarNet.

Task Scheduler owns the processes, so closing StarNet does not stop them.
A logon trigger starts them again after a reboot. If the task cannot be
registered, WMI starts them instead (survives until logoff, not reboot).
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PY = os.environ.get("HERMES_PYTHON") or sys.executable
FEED = os.path.join(HERE, "hermes_live", "hermes_feed.py")
BOT = os.path.join(HERE, "hermes.py")
TASK = "HERMES Live"


def _ps(script):
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True, text=True,
    )


def running():
    script = r"""
Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe' OR Name='py.exe'" |
  Where-Object { $_.CommandLine -match 'hermes\.py|hermes_feed\.py' } |
  Select-Object ProcessId, CommandLine | Format-List | Out-String
"""
    proc = _ps(script)
    text = (proc.stdout or "").strip()
    return text


def stop():
    script = r"""
Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe' OR Name='py.exe'" |
  Where-Object { $_.CommandLine -match 'hermes\.py|hermes_feed\.py' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
"""
    _ps(script)


def _register():
    ps = r"""
$py = '{py}'
$feed = '{feed}'
$bot = '{bot}'
$action = New-ScheduledTaskAction -Execute $py -Argument ('-u "' + $feed + '"')
$action2 = New-ScheduledTaskAction -Execute $py -Argument ('-u "' + $bot + '"')
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName '{task}' -Action $action,$action2 -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Write-Output 'REGISTER_OK'
""".format(
        py=PY.replace("'", "''"),
        feed=FEED.replace("'", "''"),
        bot=BOT.replace("'", "''"),
        task=TASK.replace("'", "''"),
    )
    proc = _ps(ps)
    return proc.returncode == 0 and "REGISTER_OK" in (proc.stdout or "")


def _wmi_start():
    script = r"""
$py = '{py}'
$feed = '{feed}'
$bot = '{bot}'
([wmiclass]'Win32_Process').Create('"' + $py + '" -u "' + $feed + '"') | Out-Null
([wmiclass]'Win32_Process').Create('"' + $py + '" -u "' + $bot + '"') | Out-Null
Write-Output 'WMI_OK'
""".format(py=PY.replace("'", "''"), feed=FEED.replace("'", "''"), bot=BOT.replace("'", "''"))
    proc = _ps(script)
    return "WMI_OK" in (proc.stdout or "")


def start(restart=False):
    if restart:
        stop()
    if _register():
        proc = _ps("Start-ScheduledTask -TaskName '{0}'".format(TASK.replace("'", "''")))
        if proc.returncode == 0:
            print("TASK_STARTED")
            return 0
    if _wmi_start():
        print("WMI_STARTED")
        return 0
    print("START_FAILED")
    return 1


def main(argv):
    if "--status" in argv:
        text = running()
        print(text or "NOT_RUNNING")
        return 0
    if "--stop" in argv:
        stop()
        print("STOPPED")
        return 0
    return start(restart="--restart" in argv)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
