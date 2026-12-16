' Starts the dashboard feed with no console window.
Set sh = CreateObject("Wscript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
here = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = here
sh.Run "cmd /c py -3 -u hermes_feed.py >> feed_stdout.log 2>&1", 0, True
