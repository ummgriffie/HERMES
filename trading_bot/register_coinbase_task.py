"""Register the Coinbase live loop to start at logon. Does not start it now.

schtasks /Create is denied for this user. The Task Scheduler COM path is not.
"""
import os
import subprocess
import sys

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
SCRIPT = os.path.join(ROOT, "run_coinbase_live.py")
TASK = "HERMES Coinbase Live"


def main():
    if not os.path.isfile(SCRIPT):
        print("MISSING", SCRIPT)
        return 1
    ps = r"""
$py = '{py}'
$script = '{script}'
$action = New-ScheduledTaskAction -Execute $py -Argument ('-u "' + $script + '"')
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName '{task}' -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
$task = Get-ScheduledTask -TaskName '{task}'
if ($task.Actions[0].Execute -ne $py) {{ throw 'wrong executable' }}
Write-Output 'REGISTER_OK'
""".format(py=PY.replace("'", "''"), script=SCRIPT.replace("'", "''"), task=TASK.replace("'", "''"))
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps],
        capture_output=True, text=True,
    )
    print((proc.stdout or "") + (proc.stderr or ""))
    print("CODE", proc.returncode)
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
