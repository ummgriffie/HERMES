' Starts hermes.py with no console window. Uses py from PATH, not a hardcoded user folder.
Set sh = CreateObject("Wscript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
here = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = here
sh.Run "cmd /c py -3 -u hermes.py >> bot_stdout.log 2>&1", 0, True
