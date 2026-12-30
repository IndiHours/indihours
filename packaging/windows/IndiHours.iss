; Inno Setup script for the IndiHours Windows installer. From the repo root,
; after PyInstaller has built dist\IndiHours:
;
;   iscc /DAppVersion=0.1.0 packaging\windows\IndiHours.iss
;
; Output: dist\IndiHours-<version>-windows-setup.exe
;
; It installs for the current user only (no admin rights needed) into
; %LOCALAPPDATA%\Programs\IndiHours. Time data lives in a different folder,
; %LOCALAPPDATA%\IndiHours (or wherever Settings points), so neither updating
; nor uninstalling touches it.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
; Held by IndiHours while it runs. Must match hold_running_mutex() in launcher.py.
#define RunningMutex "IndiHoursRunning"

[Setup]
; AppId identifies IndiHours to Windows across versions. Never change it, or
; updates install alongside the old version instead of replacing it.
AppId={{85A04CC8-0CC2-4451-96E0-F9A3370D90DC}
AppName=IndiHours
AppVersion={#AppVersion}
AppVerName=IndiHours {#AppVersion}
AppPublisher=IndiHours
AppPublisherURL=https://github.com/IndiHours/indihours
DefaultDirName={localappdata}\Programs\IndiHours
DisableDirPage=yes
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\..\dist
OutputBaseFilename=IndiHours-{#AppVersion}-windows-setup
SetupIconFile=..\..\build\icons\icon.ico
UninstallDisplayIcon={app}\IndiHours.exe
UninstallDisplayName=IndiHours
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
; StopIndiHours (below) closes a running IndiHours. This is a fallback for
; anything else that has its files open.
CloseApplications=yes
RestartApplications=no

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; Flags: unchecked
Name: "startup"; Description: "Start IndiHours when I sign in to Windows"; Flags: unchecked

[Files]
Source: "..\..\dist\IndiHours\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[InstallDelete]
; Clear out files left by the previous version before copying the new ones.
Type: filesandordirs; Name: "{app}\_internal"

[Icons]
Name: "{userprograms}\IndiHours"; Filename: "{app}\IndiHours.exe"
Name: "{userdesktop}\IndiHours"; Filename: "{app}\IndiHours.exe"; Tasks: desktopicon
Name: "{userstartup}\IndiHours"; Filename: "{app}\IndiHours.exe"; Parameters: "--no-browser"; Tasks: startup

[Run]
Filename: "{app}\IndiHours.exe"; Description: "Start IndiHours now"; Flags: nowait postinstall skipifsilent

[Code]
{ Windows can't replace or delete a program's files while it's running, so ask
  IndiHours to quit and wait until it has. A running timer is in the database
  and keeps counting. Returns False if the user gives up. }
function StopIndiHours(): Boolean;
var
  ResultCode, I: Integer;
begin
  Result := True;
  while CheckForMutexes('{#RunningMutex}') do
  begin
    Exec(ExpandConstant('{app}\IndiHours.exe'), '--quit', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
    for I := 1 to 50 do
    begin
      if not CheckForMutexes('{#RunningMutex}') then
        Break;
      Sleep(200);
    end;
    if not CheckForMutexes('{#RunningMutex}') then
    begin
      Sleep(500);  { let Windows finish closing its files }
      Exit;
    end;
    if SuppressibleMsgBox('IndiHours is still running and couldn''t be closed.' + #13#10#13#10 +
        'Click the IndiHours icon near the clock (it may be behind the ^ arrow), choose Quit IndiHours, then click Retry.',
        mbError, MB_RETRYCANCEL, IDCANCEL) <> IDRETRY then
    begin
      Result := False;
      Exit;
    end;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  if not StopIndiHours() then
    Result := 'IndiHours is still running. Quit it, then run this installer again.';
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  { usUninstall comes after the user confirms and before anything is removed. }
  if (CurUninstallStep = usUninstall) and not StopIndiHours() then
    Abort;
end;
