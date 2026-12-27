; Inno Setup script for PS5 Library Scanner. Build with build.bat (or ISCC.exe installer.iss).

#define AppName "PS5 Library Scanner"
#ifndef AppVersion
  ; build.bat passes /DAppVersion=<APP_VERSION from ps5_scanner.py>
  #define AppVersion "0.0.0"
#endif
#define AppExe "PS5 Library Scanner.exe"

[Setup]
AppId={{7C3E2B91-5A4D-4F0E-9B6A-2D8C1F4E7A35}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher={#AppName}
; Installed under C:\dev because Defender for Business ASR rule 01443614 (block executables
; without prevalence/age/trusted-list, in block mode since 2026-11-25) blocks self-built unsigned
; exes everywhere else, Program Files included. C:\dev is an ASR path exclusion.
DefaultDirName=C:\dev\_apps\{#AppName}
; One-off for the move: Inno otherwise reuses the old install path for an upgrade, which would
; silently put it back somewhere blocked. The old install must be uninstalled once.
UsePreviousAppDir=no
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
; Installs for the current user without an admin prompt; the user can choose "all users" instead.
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=installer
OutputBaseFilename=PS5LibraryScanner-Setup
SetupIconFile=app.ico
UninstallDisplayName={#AppName}
UninstallDisplayIcon={app}\{#AppExe}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
VersionInfoVersion={#AppVersion}
CloseApplications=force
RestartApplications=no

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "dist\{#AppExe}"; DestDir: "{app}"; Flags: ignoreversion
Source: "README.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent
; In-app updates run setup with /SILENT /RELAUNCH=1 so the app comes back afterwards.
Filename: "{app}\{#AppExe}"; Flags: nowait runasoriginaluser; Check: ShouldRelaunch

[UninstallDelete]
Type: filesandordirs; Name: "{localappdata}\PS5LibraryScanner"

[Code]
function ShouldRelaunch: Boolean;
begin
  Result := ExpandConstant('{param:relaunch|0}') = '1';
end;
