' Starts the Coinbase loop with no console window. The script lives in the parent folder.
Set sh = CreateObject("Wscript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
here = fso.GetParentFolderName(WScript.ScriptFullName)
parent = fso.GetParentFolderName(here)
sh.CurrentDirectory = parent
sh.Run "cmd /c py -3 -u run_coinbase_live.py >> coinbase_live_stdout.log 2>&1", 0, True
