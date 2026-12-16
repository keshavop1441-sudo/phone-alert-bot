Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
here = fso.GetParentFolderName(WScript.ScriptFullName)
bat = """" & here & "\start-dashboard.bat"" --startup"
shell.Run bat, 0, False
