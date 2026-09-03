' Start Stocks Analyzer.vbs — double-click launcher (no console window).
' Launches gui.py with the venv's pythonw.exe; safe to pin to the taskbar
' or copy a shortcut of this file to the Desktop.
Option Explicit

Dim fso, shell, here, py, script
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

here = fso.GetParentFolderName(WScript.ScriptFullName)
py = here & "\tradingview-mcp\.venv\Scripts\pythonw.exe"
script = here & "\gui.py"

If Not fso.FileExists(py) Then
    MsgBox "Python venv not found:" & vbCrLf & py, vbCritical, "Stocks Analyzer"
    WScript.Quit 1
End If
If Not fso.FileExists(script) Then
    MsgBox "gui.py not found:" & vbCrLf & script, vbCritical, "Stocks Analyzer"
    WScript.Quit 1
End If

' Run in the project directory so .env / logs / db resolve correctly.
shell.CurrentDirectory = here
shell.Run """" & py & """ """ & script & """", 0, False
