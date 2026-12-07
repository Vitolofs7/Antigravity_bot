Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = baseDir

If Not fso.FileExists(baseDir & "\.venv\Scripts\python.exe") Then
    MsgBox "No se encontro .venv\Scripts\python.exe. Ejecuta primero setup.ps1.", vbCritical, "Antigravity Bot"
    WScript.Quit 1
End If

If Not fso.FileExists(baseDir & "\.env") Then
    MsgBox "No se encontro el archivo .env. Ejecuta primero start_bot.bat para configurar tu token.", vbExclamation, "Antigravity Bot"
    WScript.Quit 1
End If

If Not fso.FolderExists(baseDir & "\logs") Then
    fso.CreateFolder(baseDir & "\logs")
End If

cmd = "cmd.exe /c """"" & baseDir & "\.venv\Scripts\python.exe"" -X utf8 -m src.main >> """ & baseDir & "\logs\bot.log"" 2>&1"""
shell.Run cmd, 0, False
MsgBox "Antigravity Bot se ha iniciado en segundo plano." & vbCrLf & "Logs en: logs\bot.log", vbInformation, "Antigravity Bot"
