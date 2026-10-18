' FFA Bot launcher for Windows. Double-click this file.
' Menu: run now, connect Telegram, schedule daily, remove schedule.
Option Explicit

Const TASK_NAME = "FFA Bot Daily"
Dim sh, fso, here, py, arg, choice, Q
Set sh  = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
Q = Chr(34)
here = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = here

' ---------- find Python ----------
Function FindPython()
    Dim cand, rc
    FindPython = ""
    For Each cand In Array("py -3", "python", "python3")
        rc = sh.Run("cmd /c " & cand & " --version >nul 2>&1", 0, True)
        If rc = 0 Then
            FindPython = cand
            Exit Function
        End If
    Next
End Function

Function IsConfigured()
    IsConfigured = fso.FileExists(here & "\.env")
End Function

' ---------- run the bot hidden, capture output ----------
Function RunReport(extraArgs)
    Dim rc
    rc = sh.Run("cmd /c set PYTHONIOENCODING=utf-8& " & py & " ffa_bot.py " & extraArgs & " > last_run.txt 2> last_error.txt", 0, True)
    RunReport = rc
End Function

Function ReadText(path, maxLen)
    Dim keepTail
    keepTail = (maxLen < 0)
    If keepTail Then maxLen = -maxLen
    Dim f, t
    ReadText = ""
    If fso.FileExists(path) Then
        If fso.GetFile(path).Size > 0 Then
            Set f = fso.OpenTextFile(path, 1, False, -2)
            t = f.ReadAll
            f.Close
            If Len(t) > maxLen Then
                If keepTail Then t = "..." & vbCrLf & Right(t, maxLen) Else t = Left(t, maxLen) & vbCrLf & "..."
            End If
            ReadText = t
        End If
    End If
End Function

Sub EnsurePackages()
    Dim rc
    rc = sh.Run("cmd /c " & py & " -c " & Q & "import requests,pandas,numpy,yfinance,feedparser" & Q & " >nul 2>&1", 0, True)
    If rc <> 0 Then
        MsgBox "First run: FFA Bot needs to download a few Python packages (about a minute). " & _
               "A black window will open, please wait until it closes.", vbInformation, "FFA Bot"
        sh.Run "cmd /c " & py & " -m pip install --user requests pandas numpy yfinance feedparser & pause", 1, True
    End If
End Sub

Sub DoSetup()
    ' visible console so you can paste the Telegram token
    sh.Run "cmd /c " & py & " ffa_bot.py --setup & pause", 1, True
End Sub

Sub DoRun(extraArgs, silent)
    Dim rc, report, errText
    If Not IsConfigured() And Not silent Then
        If MsgBox("Telegram is not connected yet. The report will only be shown here." & vbCrLf & vbCrLf & _
                  "Connect Telegram now?", vbYesNo + vbQuestion, "FFA Bot") = vbYes Then
            DoSetup
        End If
    End If
    rc = RunReport(extraArgs)
    If silent Then Exit Sub
    If rc = 0 Then
        report = ReadText(here & "\last_run.txt", 6000)
        If InStr(report, "[sent to Telegram]") > 0 Then
            MsgBox "Report built and sent to Telegram.", vbInformation, "FFA Bot"
        Else
            If MsgBox("Report built (Telegram is not connected). Open it now?", vbYesNo + vbInformation, "FFA Bot") = vbYes Then
                sh.Run "notepad.exe " & Q & here & "\last_report.txt" & Q
            End If
        End If
    Else
        errText = ReadText(here & "\last_error.txt", -900)
        MsgBox "The bot stopped with an error." & vbCrLf & vbCrLf & errText, vbCritical, "FFA Bot"
    End If
End Sub

Function IIf(c, a, b)
    If c Then IIf = a Else IIf = b
End Function

Sub DoSchedule()
    Dim t, re, cmd, rc, trVal
    t = InputBox("Run every weekday at what time? (24-hour HH:MM, your PC time)", "Schedule FFA Bot", "07:30")
    If t = "" Then Exit Sub
    Set re = New RegExp
    re.Pattern = "^([01]?[0-9]|2[0-3]):[0-5][0-9]$"
    If Not re.Test(t) Then
        MsgBox "Please use the format HH:MM, for example 07:30.", vbExclamation, "FFA Bot"
        Exit Sub
    End If
    If Len(t) = 4 Then t = "0" & t
    ' task action:  wscript.exe //B "<folder>\FFA_Bot.vbs" silent
    trVal = Q & "wscript.exe //B \" & Q & here & "\FFA_Bot.vbs\" & Q & " silent" & Q
    cmd = "schtasks /create /tn " & Q & TASK_NAME & Q & " /tr " & trVal & _
          " /sc weekly /d MON,TUE,WED,THU,FRI /st " & t & " /f"
    rc = sh.Run("cmd /c " & cmd & " > schedule_log.txt 2>&1", 0, True)
    If rc = 0 Then
        MsgBox "Done. FFA Bot will run Monday to Friday at " & t & "." & vbCrLf & _
               "Your PC must be on and you must be signed in at that time.", vbInformation, "FFA Bot"
    Else
        MsgBox "Could not create the schedule:" & vbCrLf & ReadText(here & "\schedule_log.txt", 600), vbCritical, "FFA Bot"
    End If
End Sub

Sub DoUnschedule()
    Dim rc
    rc = sh.Run("cmd /c schtasks /delete /tn " & Q & TASK_NAME & Q & " /f > schedule_log.txt 2>&1", 0, True)
    If rc = 0 Then
        MsgBox "Schedule removed.", vbInformation, "FFA Bot"
    Else
        MsgBox "No schedule found (or it could not be removed).", vbExclamation, "FFA Bot"
    End If
End Sub

' ---------- main ----------
py = FindPython()
If py = "" Then
    MsgBox "Python was not found." & vbCrLf & vbCrLf & _
           "Install Python 3.10 or newer from python.org and tick 'Add python.exe to PATH', then double-click this file again.", _
           vbCritical, "FFA Bot"
    WScript.Quit 1
End If

If WScript.Arguments.Count > 0 Then
    arg = LCase(WScript.Arguments(0))
    If arg = "silent" Then DoRun "", True : WScript.Quit 0
    If arg = "run"    Then DoRun "", False : WScript.Quit 0
    If arg = "setup"  Then DoSetup : WScript.Quit 0
End If

EnsurePackages
If Not IsConfigured() Then
    If MsgBox("Welcome to FFA Bot." & vbCrLf & vbCrLf & _
              "First, connect Telegram (takes 2 minutes). A black window will open and guide you.", _
              vbOKCancel + vbInformation, "FFA Bot") = vbOK Then DoSetup
End If

choice = InputBox("FFA BOT" & vbCrLf & vbCrLf & _
    "1 = Run now (majors, gold, oil, strength, safe havens)" & vbCrLf & _
    "2 = Run now with ALL 28 currency pairs" & vbCrLf & _
    "3 = Connect / reconnect Telegram" & vbCrLf & _
    "4 = Schedule daily (Mon-Fri)" & vbCrLf & _
    "6 = Test Telegram connection (self-test)" & vbCrLf & _
    "5 = Remove schedule", "FFA Bot", "1")

Select Case Trim(choice)
    Case "1" : DoRun "", False
    Case "2" : DoRun "--pairs all", False
    Case "3" : DoSetup
    Case "4" : DoSchedule
    Case "5" : DoUnschedule
    Case "6" : sh.Run "cmd /c " & py & " ffa_bot.py --doctor & pause", 1, True
End Select
