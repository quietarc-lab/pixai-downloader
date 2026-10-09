Option Explicit

Dim shell, fileSystem, projectRoot, runOncePath, minimumCreatedDate, maxRuntimeMinutes, command, exitCode

Set shell = CreateObject("WScript.Shell")
Set fileSystem = CreateObject("Scripting.FileSystemObject")

projectRoot = fileSystem.GetParentFolderName(WScript.ScriptFullName)
runOncePath = fileSystem.BuildPath(projectRoot, "run_once.ps1")
minimumCreatedDate = "2026-08-07"
If WScript.Arguments.Count > 0 Then
    minimumCreatedDate = WScript.Arguments(0)
End If
maxRuntimeMinutes = "60"
If WScript.Arguments.Count > 1 Then
    maxRuntimeMinutes = WScript.Arguments(1)
End If

shell.CurrentDirectory = projectRoot
command = "powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden " & _
          "-ExecutionPolicy Bypass -File " & Quote(runOncePath) & _
          " -MinimumCreatedDate " & minimumCreatedDate & _
          " -MaxRuntimeMinutes " & maxRuntimeMinutes

exitCode = shell.Run(command, 0, True)
WScript.Quit exitCode

Function Quote(value)
    Quote = Chr(34) & value & Chr(34)
End Function
